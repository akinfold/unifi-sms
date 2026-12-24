"""Use QMI and a serial AT fallback under one modem lock."""

import csv
import hashlib
import re
import shlex
import time
from contextlib import ExitStack
from io import StringIO

from . import qmi_info
from .audit import at_fields, at_rejection, digest, event, parameterized, trace
from .balance import BalanceReplyTimeout, balance_pdu, parse_cusd, service_provider_name, ussd_code
from .lte_statistics import TRAFFIC_COMMAND, parse_traffic_counters, parse_signal_quality
from .outbound import OutboundError, OutboundSimChanged, OutboundUnknown, submit_pdu
from .qmi import Rejected, ResponseTimeout, _DMS, open_wms
from .qmi_storage import QmiStorage
from .qmi_ussd import prepare_ussd, request_ussd
from .ssh import MODEL_COMMAND, SSHCommandError, command_deadline, read_command


MODEM_DEVICE = "/dev/ttyUSB2"
SMS_STORAGE = "SM"

_BEGIN = "__UNIFI_SMS_BEGIN__"
_READY = "__UNIFI_SMS_READY__"
_MAX_RESPONSE = 256 * 1024
_HEX = re.compile(r"^[0-9A-Fa-f]+$")
_LIST_HEADER = re.compile(r"^\+CMGL:\s*(\d+)\s*,\s*([0-3])\s*,")
_READ_HEADER = re.compile(r"^\+CMGR:\s*[01]\s*,")
_CHARSET_NAME = r"[A-Z0-9][A-Z0-9_-]{0,19}"
_UNICODE_CHARSETS = ("UTF-8", "UCS2")


RESPONSE_TIMEOUT = 15


class ModemResponseFailure(TimeoutError):
    def __init__(self, *, boot_id="", unanswered=True):
        super().__init__("The modem did not return a valid AT response.")
        self.boot_id = boot_id
        self.unanswered = unanswered


class ModemDualResponseFailure(ModemResponseFailure):
    """Both status requests timed out after their transports were ready."""

    def __init__(self, *, boot_id=""):
        super().__init__(boot_id=boot_id)
        self.args = ("Neither QMI nor AT returned a modem status response before the timeout.",)


class ModemError(RuntimeError):
    """An SSH transport or modem command failed."""


class ATRejected(ModemError):
    """The modem returned a final error result."""


def parse_private_key(value):
    """Parse an unencrypted SSH private key without exposing parser diagnostics."""
    import paramiko

    for key_type in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            return key_type.from_private_key(StringIO(value))
        except Exception:
            continue
    raise ValueError("Invalid SSH private key")


def parse_host_keys(value):
    """Parse OpenSSH known_hosts lines for strict host verification."""
    import paramiko

    keys = paramiko.HostKeys()
    count = 0
    for line in value.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            entry = paramiko.hostkeys.HostKeyEntry.from_line(line)
            if entry is None or not entry.hostnames or entry.key is None:
                raise ValueError
            for hostname in entry.hostnames:
                keys.add(hostname, entry.key.get_name(), entry.key)
            count += 1
        except Exception:
            raise ValueError("Invalid SSH host keys") from None
    if not count:
        raise ValueError("Invalid SSH host keys")
    return keys


class ModemClient:
    """Keep the modem lock across reads and deletions in one SSH context.

    Authentication uses only the selected credential. The host key must match
    supplied known_hosts data. Never replay a submission on another interface.
    """

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        key_filename: str,
        known_hosts: str,
        device: str = MODEM_DEVICE,
        storage: str = SMS_STORAGE,
        timeout: float = RESPONSE_TIMEOUT,
        *,
        auth_method: str = "key_file",
        password: str = "",
        private_key: str = "",
        host_keys: str = "",
    ):
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise ValueError("Invalid SSH port")
        if storage not in ("SM", "ME"):
            raise ValueError("Storage must be SM or ME")
        if not isinstance(device, str) or re.fullmatch(r"/dev/[A-Za-z0-9._/-]+", device) is None:
            raise ValueError("Device must be an absolute /dev path")
        if timeout <= 0:
            raise ValueError("Timeout must be positive")
        if auth_method not in ("key_file", "private_key", "password"):
            raise ValueError("Invalid SSH authentication method")
        if auth_method == "password" and not password:
            raise ValueError("Missing SSH password")
        if auth_method == "private_key" and not private_key:
            raise ValueError("Missing SSH private key")
        if auth_method == "key_file" and not key_filename:
            raise ValueError("Missing SSH key file")
        if not host_keys and not known_hosts:
            raise ValueError("Missing SSH host keys")
        self.host, self.port, self.username = host, port, username
        self.key_filename, self.known_hosts = key_filename, known_hosts
        self.device, self.storage, self.timeout = device, storage, timeout
        self.auth_method, self.password = auth_method, password
        self.private_key, self.host_keys = private_key, host_keys
        self._ssh = None
        self._channel = None
        self._buffer = b""
        self._original_mode = None
        self._resources = ExitStack()
        self._reset_interfaces()

    def _reset_interfaces(self):
        self._wms = None
        self._qmi_unavailable = False
        self._stores = {}
        self._at_pdu_mode = False
        self._at_sms_storage = None
        self._at_failed = False

    @parameterized("modem.session.open", lambda self: {
        "protocol": "ssh", "endpoint_id": digest(self.host), "port": self.port,
        "username_id": digest(self.username), "auth_method": self.auth_method,
        "timeout": self.timeout, "device_id": digest(self.device), "storage": self.storage,
    })
    def __enter__(self):
        try:
            self._connect()
            self._open_port()
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def _prepare_at_sms(self, storage):
        if self._at_failed:
            raise ModemError("The previous AT command did not finish")
        if self._at_sms_storage == storage:
            return
        if not self._at_pdu_mode:
            lines = self._request("+CMGF?")
            modes = [re.fullmatch(r"\+CMGF:\s*([01])", line) for line in lines]
            self._original_mode = next((int(match[1]) for match in modes if match), None)
            if self._original_mode is None:
                raise ModemError("Missing modem message mode")
            self._request("+CMGF=0")
            self._at_pdu_mode = True
        previous = self._stores.get(self._at_sms_storage)
        if previous is not None:
            previous._listed.clear()
            previous._verified = None
        self._at_sms_storage = None
        self._request(f'+CPMS="{storage}"')
        self._at_sms_storage = storage

    def _qmi(self):
        """Reuse the first working QMI bridge for the rest of the locked session."""
        if self._ssh is None or self._qmi_unavailable:
            raise ModemError("QMI is unavailable")
        if self._wms is None:
            try:
                self._wms = self._open_qmi(1)
            except ResponseTimeout:
                # Only CTL Open runs here. Never replay a service request on a new channel.
                event("requests", "qmi.retry", protocol="qmi", attempt=2, reason="open_timeout")
                self._wms = self._open_qmi(2)
            finally:
                self._qmi_unavailable = self._wms is None
        return self._wms

    def _open_qmi(self, attempt):
        with trace("qmi.connect", protocol="qmi", timeout=self.timeout, attempt=attempt):
            return self._resources.enter_context(
                open_wms(self._ssh, self.timeout, self.device, messaging=False, attempt=attempt)
            )

    def _messaging(self):
        wms = self._qmi()
        wms.ensure_messaging()
        return wms

    def _dms(self):
        try:
            wms = self._qmi()
            wms.ensure_client(_DMS)
        except ResponseTimeout:
            # A silent proxy or failed allocation is not evidence of modem silence.
            raise ModemError("Could not establish a QMI status session") from None
        return wms

    def _probe_qmi(self):
        return qmi_info.operating_mode(self._dms())

    def _connect(self):
        import paramiko

        ssh = paramiko.SSHClient()
        self._ssh = ssh
        if self.host_keys:
            inline_keys = parse_host_keys(self.host_keys)
            for hostname, keytypes in inline_keys.items():
                for keytype, key in keytypes.items():
                    ssh.get_host_keys().add(hostname, keytype, key)
        else:
            ssh.load_host_keys(self.known_hosts)
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        authentication = (
            {"password": self.password}
            if self.auth_method == "password"
            else {"pkey": parse_private_key(self.private_key)}
            if self.auth_method == "private_key"
            else {"key_filename": self.key_filename}
        )
        with trace("ssh.connect", protocol="ssh", endpoint_id=digest(self.host),
                   port=self.port, username_id=digest(self.username),
                   auth_method=self.auth_method, timeout=self.timeout):
            ssh.connect(
                self.host,
                port=self.port,
                username=self.username,
                look_for_keys=False,
                allow_agent=False,
                timeout=self.timeout,
                auth_timeout=self.timeout,
                banner_timeout=self.timeout,
                **authentication,
            )

    def _open_port(self):
        ssh = self._ssh
        with command_deadline(ssh, self.timeout) as deadline:
            channel = ssh.get_transport().open_session(
                timeout=max(0.001, deadline - time.monotonic())
            )
            self._channel = channel
            channel.settimeout(max(0.001, deadline - time.monotonic()))
            channel.set_combine_stderr(True)
            with trace("ssh.serial.start", protocol="ssh", command_type="serial_bridge",
                       device_id=digest(self.device), timeout=self.timeout):
                channel.exec_command(self._remote_script())
                budget = [0]
                while True:
                    line = self._read_line(deadline, budget)
                    if line == _READY:
                        break
                    if "LOCK_TIMEOUT" in line or "ermission denied" in line:
                        raise ModemError("The modem port is unavailable.")

    def __exit__(self, exc_type, exc_value, traceback):
        self._resources.close()
        self._reset_interfaces()
        channel = self._channel
        self._channel = None
        if channel is not None:
            try:
                if self._original_mode == 1 and not channel.closed:
                    self._channel = channel
                    self._request("+CMGF=1")
                    self._channel = None
            except Exception:
                self._channel = None
            try:
                if not channel.closed:
                    with trace("ssh.serial.stop", protocol="ssh", command_type="serial_exit"):
                        channel.sendall("EXIT\n")
                        channel.shutdown_write()
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline:
                            channel.settimeout(max(0.01, deadline - time.monotonic()))
                            if not channel.recv(4096):
                                break
            except Exception:
                pass
            finally:
                channel.close()
        if self._ssh is not None:
            self._ssh.close()
            self._ssh = None
        self._buffer = b""
        self._original_mode = None

    def _remote_script(self) -> str:
        device = shlex.quote(self.device)
        lock_attempts = max(1, min(30, int(self.timeout) - 2))
        return f'''exec 2>&1
umask 077
device={device}
lock=/tmp/unifi-sms-modem.lock
n=0
while ! mkdir "$lock" 2>/dev/null; do
    n=$((n + 1))
    if [ "$n" -ge {lock_attempts} ]; then echo LOCK_TIMEOUT; exit 1; fi
    sleep 1
done
reader=
prompt=
old=
cleanup() {{
    if [ -n "$prompt" ]; then printf '\\033' > "$device"; fi
    if [ -n "$reader" ]; then kill "$reader" 2>/dev/null; wait "$reader" 2>/dev/null; fi
    if [ -n "$old" ]; then stty -F "$device" "$old" 2>/dev/null; fi
    rmdir "$lock" 2>/dev/null
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
printf '{_READY}\\n'
while IFS= read -r command; do
    if [ "$command" = EXIT ]; then break; fi
    if [ -z "$reader" ]; then
        old=$(stty -F "$device" -g) || exit 1
        stty -F "$device" raw -echo || exit 1
        cat "$device" &
        reader=$!
    fi
    if [ -n "$prompt" ]; then
        case "$command" in
            DATA:*)
                hex=${{command#DATA:}}
                case "$hex" in ''|*[!0-9A-F]*) exit 1;; esac
                [ "${{#hex}}" -le 400 ] || exit 1
                printf '%s\\032' "$hex" > "$device" || exit 1
                prompt=
                continue ;;
            *) printf '\\033' > "$device"; prompt= ;;
        esac
    fi
    case "$command" in
        '+CCID'|'+CIMI'|'+CUSD=?'|'+CUSD?'|'+CUSD=0'|'+CUSD=1'|'+CUSD=2'|'+CRSM=176,12258,0,0,10'|'+CSCA?'|'+CMGS=?') ;;
        '+CRSM=176,28589,0,0,4'|'+CRSM=176,28486,0,0,17') ;;
        '+CSCS?'|'+CSCS=?') ;;
        '!GSTATUS?') ;;
        '+CSCS="'*'"')
            charset=${{command#???????}}
            charset=${{charset%?}}
            case "$charset" in ''|*[!A-Z0-9_-]*) exit 1;; esac
            [ "${{#charset}}" -le 20 ] || exit 1 ;;
        '+CUSD=1,"'*'",15')
            code=${{command#?????????}}
            code=${{code%????}}
            case "$code" in
                [*#]*'#')
                    case "$code" in *[!0-9*#]*) exit 1;; esac
                    [ "${{#code}}" -le 32 ] || exit 1 ;;
                002A*0023|0023*0023)
                    [ "${{#code}}" -le 128 ] || exit 1
                    while [ -n "$code" ]; do
                        rest=${{code#????}}
                        unit=${{code%"$rest"}}
                        case "$unit" in 002A|0023|003[0-9]) ;; *) exit 1;; esac
                        code=$rest
                    done ;;
                *) exit 1 ;;
            esac ;;
        +CMGS=*)
            number=${{command#*=}}
            case "$number" in ''|*[!0-9]*) exit 1;; esac
            prompt=1 ;;
        '+CNUM'|'+CMGF?'|'+CMGF=0'|'+CMGF=1'|'+CPMS="SM"'|'+CPMS="ME"'|'+CMGL=4') ;;
        +CMGR=*|+CMGD=*)
            number=${{command#*=}}
            case "$number" in ''|*[!0-9]*) exit 1;; esac ;;
        *) exit 1;;
    esac
    printf '{_BEGIN}\\n'
    printf 'AT%s\\r' "$command" > "$device" || exit 1
done
'''

    def _read_line(
        self, deadline: float, budget: list[int] | None = None, *, prompt=False
    ) -> str:
        channel = self._channel
        if channel is None:
            raise ModemError("Modem session is closed")
        while b"\n" not in self._buffer:
            if prompt and self._buffer.lstrip(b"\r ").startswith(b"> "):
                self._buffer = self._buffer.lstrip(b"\r ")[2:]
                return "> "
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Modem response timed out")
            channel.settimeout(remaining)
            try:
                chunk = channel.recv(4096)
            except TimeoutError as exc:
                raise TimeoutError("Modem response timed out") from exc
            if not chunk:
                raise ModemError("Modem session closed unexpectedly")
            if budget is not None:
                budget[0] += len(chunk)
                if budget[0] > _MAX_RESPONSE:
                    raise ModemError("Modem response exceeds limit")
            self._buffer += chunk
            if len(self._buffer) > _MAX_RESPONSE:
                raise ModemError("Modem response exceeds limit")
        line, self._buffer = self._buffer.split(b"\n", 1)
        line = line.strip(b"\r ")
        encoding = "utf-8" if line.startswith(b"+CUSD:") else "ascii"
        return line.decode(encoding, errors="replace")

    @parameterized("at.command", lambda self, command: {**at_fields(command), "timeout": self.timeout})
    def _request(self, command: str) -> list[str]:
        waiting = False
        try:
            if self._channel is None:
                raise ModemError("Modem session is closed")
            deadline = time.monotonic() + self.timeout
            self._channel.sendall(command + "\n")
            budget = [0]
            while self._read_line(deadline, budget) != _BEGIN:
                pass
            lines = []
            waiting = True
            while True:
                line = self._read_line(deadline, budget).strip()
                if line:
                    waiting = False
                if not line or line == "AT" + command:
                    continue
                if line == "OK":
                    return lines
                if line == "ERROR" or line.startswith(("+CMS ERROR:", "+CME ERROR:")):
                    raise ATRejected(line)
                lines.append(line)
        except ATRejected:
            raise
        except TimeoutError as error:
            self._at_failed = True
            raise ModemResponseFailure(unanswered=waiting and not self._buffer.strip()) from error
        except Exception:
            self._at_failed = True
            raise

    def phone_numbers(self) -> list[str]:
        """Prefer the DMS number and use CNUM when DMS cannot supply one."""
        silent = False
        try:
            number = self._dms().subscriber_number()
            if number:
                return [number]
        except ResponseTimeout:
            silent = True
        except Exception:
            pass
        try:
            lines = self._request("+CNUM")
        except ModemResponseFailure as error:
            if silent and error.unanswered:
                raise ModemDualResponseFailure() from None
            raise
        numbers = []
        for line in lines:
            if line.startswith("+CMTI:"):
                continue
            if not line.startswith("+CNUM:"):
                raise ModemError("Unexpected CNUM response")
            try:
                fields = next(
                    csv.reader([line.split(":", 1)[1].strip()], strict=True, skipinitialspace=True)
                )
                if len(fields) < 3 or not fields[2].strip().isdigit():
                    raise ValueError
                number = fields[1].strip()
                if not number:
                    continue
                if not re.fullmatch(r"\+?[0-9]{1,20}", number):
                    raise ValueError
                if int(fields[2]) == 145 and not number.startswith("+"):
                    number = "+" + number
                if number not in numbers:
                    numbers.append(number)
            except (csv.Error, ValueError, IndexError) as exc:
                raise ModemError("Invalid CNUM response") from exc
        return numbers

    def balance_subscriber_number(self):
        """Read an unambiguous international subscriber number, if available."""
        try:
            numbers = [number for number in self.phone_numbers() if re.fullmatch(r"\+[1-9][0-9]{1,14}", number)]
        except (ModemError, TimeoutError):
            numbers = []
        if len(numbers) == 1:
            return numbers[0]
        return ""

    def balance_carrier_name(self):
        """Read the optional service provider name stored on the SIM."""
        try:
            return qmi_info.carrier_name(self._qmi())
        except Exception:
            pass
        try:
            lines = self._request("+CRSM=176,28486,0,0,17")
            for line in lines:
                match = re.fullmatch(r'\+CRSM:\s*144,\s*0,\s*"([0-9A-Fa-f]{34})"', line)
                if match:
                    return service_provider_name(bytes.fromhex(match[1]))
        except (ModemError, TimeoutError, ValueError):
            pass
        return ""

    def _sim_identity(self):
        try:
            return qmi_info.sim_identity(self._qmi())
        except Exception:
            pass
        try:
            lines = self._request("+CCID")
        except ATRejected:
            lines = []
        for line in lines:
            match = re.fullmatch(r'(?:\+CCID:\s*)?"?([0-9]{18,22})[Ff]?"?', line)
            if match:
                return hashlib.sha256(match[1].encode("ascii")).hexdigest()
        # EF_ICCID stores two decimal digits per byte, low nibble first.
        for line in self._request("+CRSM=176,12258,0,0,10"):
            match = re.fullmatch(r'\+CRSM:\s*144,\s*0,\s*"([0-9A-Fa-f]{20})"', line)
            if match:
                digits = "".join(match[1][i : i + 2][::-1] for i in range(0, 20, 2)).rstrip("fF")
                if re.fullmatch(r"[0-9]{18,20}", digits):
                    return hashlib.sha256(digits.encode("ascii")).hexdigest()
        raise OutboundError("Could not identify the SIM.")

    def _sms_center(self):
        try:
            return qmi_info.sms_center(self._qmi())
        except Exception:
            pass
        for line in self._request("+CSCA?"):
            match = re.fullmatch(r'\+CSCA:\s*"(\+?)([0-9]{1,20})",\s*(129|145|161)', line)
            if match:
                return match[2], 145 if match[1] else int(match[3])
        raise OutboundError("Could not read the SMS center address.")

    def outbound_capabilities(self):
        """Return the SIM fingerprint, candidate profiles, and detected subscriber number."""
        try:
            sim = self._sim_identity()
            try:
                numbers = self.phone_numbers()
            except (ModemError, TimeoutError):
                numbers = []
            phone = next((n for n in numbers if re.fullmatch(r"\+[1-9][0-9]{1,14}", n)), "")
            profiles = []
            try:
                self._messaging()
                self._sms_center()
                profiles.extend(["qmi_ims_off", "qmi_ims_on"])
            except Exception:
                pass
            # This discovery screen also tests whether AT can be offered as a backup.
            try:
                self._request("+CMGS=?")
                profiles.append("at_pdu")
            except (ModemError, TimeoutError):
                pass
            return sim, profiles, phone
        except Exception:
            raise OutboundError("Could not inspect the modem and SIM.") from None

    def _check_sim(self, expected_sim):
        if self._sim_identity() != expected_sim:
            raise OutboundSimChanged("The SIM has changed. Test the current SIM before sending.")

    def _home_network(self) -> str:
        try:
            return qmi_info.home_network(self._qmi())
        except Exception:
            pass
        try:
            # EF_AD byte 4 gives the MNC length that CIMI leaves ambiguous.
            for line in self._request("+CRSM=176,28589,0,0,4"):
                match = re.fullmatch(r'\+CRSM:\s*144,\s*0,\s*"([0-9A-Fa-f]{6}[0-9A-Fa-f][23])"', line)
                if match:
                    length = 3 + int(match[1][-1])
                    for imsi in self._request("+CIMI"):
                        if re.fullmatch(r"[0-9]{14,15}", imsi):
                            return imsi[:length]
                    break
        except (ModemError, TimeoutError):
            pass
        return ""

    def balance_identity(self, *, include_network=True) -> tuple[str, str]:
        """Return the SIM fingerprint and its home network if requested and available."""
        try:
            sim = self._sim_identity()
        except Exception:
            raise OutboundError("Could not inspect the modem and SIM.") from None
        return sim, self._home_network() if include_network else ""

    def request_balance(self, profile, *, expected_sim, sms_profile=None, on_ussd_start=None):
        """Send one carrier request without retrying an uncertain submission."""
        try:
            if self._channel is None or not expected_sim:
                raise OutboundError("A locked modem session and a tested SIM are required.")
            if not isinstance(profile, dict):
                raise ValueError("Invalid balance profile.")
            transport = profile.get("transport")
            if transport in ("ussd", "code"):
                code = ussd_code(profile.get("code"))
                timeout = profile.get("timeout", 30)
                max_timeout = 300 if transport == "code" else 60
                if (isinstance(timeout, bool) or not isinstance(timeout, (float, int))
                        or not 1 <= timeout <= max_timeout):
                    raise ValueError("Invalid USSD timeout.")
                try:
                    wms = self._qmi()
                    prepare_ussd(wms)
                except Exception:
                    wms = None
                    self._request("+CUSD=?")
                self._check_sim(expected_sim)
                options = {
                    "sms_reply": transport == "code",
                    "on_start": on_ussd_start if transport == "ussd" else None,
                }
                if wms is not None:
                    return request_ussd(wms, code, min(timeout, 60), **options)
                return self._request_ussd(code, min(timeout, 60), **options)
            if transport != "sms":
                raise OutboundError("This balance profile has no modem request.")
            selected = "qmi_ims_off" if sms_profile is None else sms_profile
            if selected not in ("at_pdu", "qmi_ims_off", "qmi_ims_on"):
                raise OutboundError("Unsupported sending profile.")
            pdu = balance_pdu(profile.get("destination"), profile.get("text", ""))
            if selected == "at_pdu":
                self._check_sim(expected_sim)
                self._send_at(pdu)
            else:
                try:
                    wms = self._messaging()
                    qmi_pdu = balance_pdu(
                        profile.get("destination"), profile.get("text", ""), self._sms_center()
                    )
                except Exception:
                    if sms_profile is not None:
                        raise
                    wms = None
                self._check_sim(expected_sim)
                # Only preparation can choose another route. A send is never replayed.
                if wms is None:
                    self._send_at(pdu)
                else:
                    wms.send(qmi_pdu, selected == "qmi_ims_on")
            return None
        except (OutboundError, OutboundUnknown, ValueError):
            raise
        except Exception:
            raise OutboundError("Could not prepare the modem for a balance request.") from None

    def _ussd_charsets(self):
        try:
            for line in self._request("+CSCS?"):
                match = re.fullmatch(rf'\+CSCS:\s*"({_CHARSET_NAME})"', line, re.ASCII)
                if match:
                    original = match[1]
                    break
            else:
                return None, None
        except ATRejected:
            return None, None
        if original in _UNICODE_CHARSETS:
            return original, original
        try:
            supported = {
                name for line in self._request("+CSCS=?") if line.startswith("+CSCS:")
                for name in re.findall(rf'"({_CHARSET_NAME})"', line, re.ASCII)
            }
        except ATRejected:
            supported = set()
        return original, next((name for name in _UNICODE_CHARSETS if name in supported), original)

    @parameterized("at.ussd", lambda self, code, timeout, *, sms_reply=False, on_start=None: {
        "protocol": "at", "command_type": "+CUSD", "command_id": digest(code),
        "timeout": timeout, "sms_reply": sms_reply,
    })
    def _request_ussd(self, code, timeout, *, sms_reply=False, on_start=None):
        original = next((line for line in self._request("+CUSD?")
                         if re.fullmatch(r"\+CUSD:\s*[01]", line)), None)
        if original is None:
            raise OutboundError("Could not read the USSD reporting mode.")
        restore = original.rsplit(":", 1)[1].strip() == "0"
        original_charset, charset = (None, None) if sms_reply else self._ussd_charsets()
        started = False
        accepted = False
        try:
            if charset != original_charset:
                try:
                    self._request(f'+CSCS="{charset}"')
                except ATRejected:
                    charset = original_charset
            wire_code = code.encode("utf-16-be").hex().upper() if charset == "UCS2" else code
            command = f'+CUSD=1,"{wire_code}",15'
            budget = [0]
            if on_start and not on_start():
                return None
            deadline = time.monotonic() + timeout
            self._channel.settimeout(timeout)
            # A failed write may still have reached the modem. Never replay it.
            started = True
            self._channel.sendall(command + "\n")
            while self._read_line(deadline, budget) != _BEGIN:
                pass
            result = None
            received = False
            while True:
                line = self._read_line(deadline, budget)
                if line == "OK":
                    accepted = True
                elif line.startswith("+CUSD:"):
                    result = parse_cusd(line, charset=charset)
                    received = True
                elif line == "ERROR" or line.startswith(("+CMS ERROR:", "+CME ERROR:")):
                    raise at_rejection(OutboundError, "The modem rejected the USSD request.", line)
                if accepted and sms_reply:
                    return None
                if accepted and received:
                    return result
        except (OutboundError, OutboundUnknown):
            raise
        except TimeoutError:
            if not started:
                raise
            if not sms_reply:
                raise BalanceReplyTimeout("The modem did not confirm the USSD result.") from None
            raise OutboundUnknown("The modem did not confirm the USSD result.") from None
        except Exception:
            if not started:
                raise
            raise OutboundUnknown("The modem did not confirm the USSD result.") from None
        finally:
            if started:
                if not (sms_reply and accepted):
                    try:
                        self._request("+CUSD=2")
                    except Exception:
                        pass
                # Cancelling an acknowledged code could abort the carrier's SMS reply.
                if restore:
                    try:
                        self._request("+CUSD=0")
                    except Exception:
                        pass
            if charset != original_charset:
                try:
                    self._request(f'+CSCS="{original_charset}"')
                except Exception:
                    pass

    @parameterized("modem.sms.submit", lambda self, profile, phone, text, *, expected_sim: {
        "profile": profile if profile in {"at_pdu", "qmi_ims_off", "qmi_ims_on"} else "unknown",
        "recipient_id": digest(phone), "sim_id": digest(expected_sim), "body_id": digest(text),
        "payload_bytes": len(text.encode("utf-8")),
    })
    def send_sms(self, profile, phone, text, *, expected_sim):
        """Submit one message after checking the SIM while the modem lock is held."""
        try:
            if self._channel is None or not expected_sim:
                raise OutboundError("A locked modem session and a tested SIM are required.")
            if profile == "at_pdu":
                pdu = submit_pdu(phone, text)
                self._check_sim(expected_sim)
                return self._send_at(pdu)
            if profile not in ("qmi_ims_off", "qmi_ims_on"):
                raise OutboundError("Unsupported sending profile.")
            wms = self._messaging()
            pdu = submit_pdu(phone, text, self._sms_center())
            self._check_sim(expected_sim)
            return wms.send(pdu, profile == "qmi_ims_on")
        except (OutboundError, OutboundUnknown):
            raise
        except Exception:
            raise OutboundError("Could not prepare the modem for submission.") from None

    @parameterized("at.sms.submit", lambda self, pdu: {
        "protocol": "at", "command_type": "+CMGS", "payload_id": digest(pdu),
        "payload_bytes": len(pdu), "timeout": self.timeout,
    })
    def _send_at(self, pdu):
        self._prepare_at_sms(self.storage)
        deadline = time.monotonic() + self.timeout
        budget = [0]
        command = f"+CMGS={len(pdu) - 1 - pdu[0]}"
        self._channel.settimeout(self.timeout)
        self._channel.sendall(command + "\n")
        while self._read_line(deadline, budget) != _BEGIN:
            pass
        while True:
            line = self._read_line(deadline, budget, prompt=True)
            if line.strip() == ">":
                break
            if line == "ERROR" or line.startswith(("+CMS ERROR:", "+CME ERROR:")):
                raise at_rejection(OutboundError, "The modem rejected the SMS prompt.", line)
        try:
            self._channel.settimeout(self.timeout)
            self._channel.sendall("DATA:" + pdu.hex().upper() + "\n")
            deadline = time.monotonic() + self.timeout
            reference = None
            while True:
                line = self._read_line(deadline, budget)
                match = re.fullmatch(r"\+CMGS:\s*([0-9]{1,3})(?:,\s*[0-9A-Fa-f]+)?", line)
                if match and int(match[1]) <= 255:
                    reference = match[1]
                elif line == "OK":
                    if reference is not None:
                        return reference
                    raise OutboundUnknown("The modem returned no submission reference.")
                elif line == "ERROR" or line.startswith(("+CMS ERROR:", "+CME ERROR:")):
                    if reference is not None or line in ("+CMS ERROR: 332", "+CMS ERROR: 500"):
                        raise at_rejection(OutboundUnknown, "The modem could not confirm submission.", line)
                    raise at_rejection(OutboundError, "The modem rejected the message.", line)
        except (OutboundError, OutboundUnknown):
            raise
        except Exception:
            raise OutboundUnknown("The modem did not confirm submission.") from None

    def device_model(self) -> str:
        if self._ssh is None:
            raise ModemError("Modem session is closed")
        try:
            raw = read_command(
                self._ssh,
                MODEL_COMMAND,
                timeout=self.timeout,
            )
        except SSHCommandError:
            raise ModemError("Could not read device model") from None
        try:
            model = raw.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise ModemError("Invalid device model") from exc
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,63}", model) is None:
            raise ModemError("Invalid device model")
        return model

    def traffic_counters(self) -> tuple[str, int, int] | None:
        if self._ssh is None:
            raise ModemError("Modem session is closed")
        try:
            counters = qmi_info.traffic_counters(self._qmi())
            if counters is not None:
                return counters
        except Exception:
            pass
        try:
            raw = read_command(self._ssh, TRAFFIC_COMMAND, timeout=min(self.timeout, 5))
        except SSHCommandError:
            return None
        return parse_traffic_counters(raw)

    def signal_quality(self) -> dict[str, float]:
        try:
            return qmi_info.signal_quality(self._qmi())
        except Exception:
            pass
        try:
            return parse_signal_quality(self._request("!GSTATUS?"))
        except ATRejected:
            return {}

    def sms_storage(self, name):
        """Keep independent slot lists for the two stores under the same modem lock."""
        if name not in ("SM", "ME"):
            raise ValueError("Storage must be SM or ME")
        if name not in self._stores:
            self._stores[name] = _SmsStorage(self, name)
        return self._stores[name]

    def list_pdus(self) -> dict[int, str]:
        return self.sms_storage(self.storage).list_pdus()

    def read_pdu(self, slot: int) -> str | None:
        return self.sms_storage(self.storage).read_pdu(slot)

    def delete(self, slot: int) -> None:
        self.sms_storage(self.storage).delete(slot)


class _SmsStorage:
    """Bind all reads and deletes for one listing to its original interface and store."""

    def __init__(self, client, name):
        self._client = client
        self.storage = name
        self._storage_client = None
        self._at_storage = False
        self._listed = {}
        self._verified = None

    def _check_session(self):
        if self._client._stores.get(self.storage) is not self:
            raise ModemError("The SMS storage session has ended")

    def _request(self, command):
        if self._client._at_failed or self._client._at_sms_storage != self.storage:
            raise ModemError("The AT storage selection is no longer valid")
        return self._client._request(command)

    @staticmethod
    def _slot(slot: int) -> int:
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            raise ValueError("Slot must be a nonnegative integer")
        return slot

    def list_pdus(self) -> dict[int, str]:
        """Pin the storage interface before exposing slot numbers to the importer."""
        self._check_session()
        self._listed = {}
        self._verified = None
        if self._storage_client is not None:
            return self._storage_client.list_pdus()
        if not self._at_storage:
            try:
                storage = QmiStorage(self._client._messaging(), self.storage)
            except Exception:
                storage = None
            if storage is not None:
                try:
                    found = storage.list_pdus()
                except (Rejected, OSError, EOFError):
                    pass
                else:
                    self._storage_client = storage
                    return found
        self._client._prepare_at_sms(self.storage)
        lines = self._request("+CMGL=4")
        found = {}
        seen = set()
        slot = None
        for line in lines:
            header = _LIST_HEADER.match(line)
            if header:
                if slot is not None:
                    raise ModemError("Missing PDU after CMGL header")
                slot = int(header[1])
                received = header[2] in ("0", "1")
                if slot in seen:
                    raise ModemError("Duplicate modem slot")
                seen.add(slot)
            elif slot is not None and _HEX.fullmatch(line) and len(line) % 2 == 0:
                if received:
                    found[slot] = line.upper()
                slot = None
            elif not line.startswith("+CMTI:"):
                raise ModemError("Unexpected CMGL response")
        if slot is not None:
            raise ModemError("Missing PDU after CMGL header")
        self._at_storage = True
        self._listed = found.copy()
        return found

    def read_pdu(self, slot: int) -> str | None:
        """Read one slot and return None only when the modem reports it missing."""
        self._check_session()
        self._verified = None
        slot = self._slot(slot)
        if self._storage_client is not None:
            return self._storage_client.read_pdu(slot)
        if not self._at_storage:
            raise ModemError("List messages before reading a storage slot")
        try:
            lines = self._request(f"+CMGR={slot}")
        except ModemError as exc:
            if str(exc).strip() == "+CMS ERROR: 321":
                return None
            raise
        header = False
        pdu = None
        for line in lines:
            if _READ_HEADER.match(line):
                if header:
                    raise ModemError("Multiple CMGR headers")
                header = True
            elif header and _HEX.fullmatch(line) and len(line) % 2 == 0:
                if pdu is not None:
                    raise ModemError("Multiple PDUs in CMGR response")
                pdu = line.upper()
            elif not line.startswith("+CMTI:"):
                raise ModemError("Unexpected CMGR response")
        if not header or pdu is None:
            raise ModemError("Missing PDU in CMGR response")
        if self._listed.get(slot) == pdu:
            self._verified = slot
        return pdu

    def delete(self, slot: int) -> None:
        """Delete one verified slot once, even if the acknowledgement is lost."""
        self._check_session()
        slot = self._slot(slot)
        if self._storage_client is not None:
            return self._storage_client.delete(slot)
        if not self._at_storage:
            raise ModemError("List messages before deleting a storage slot")
        if self._verified != slot:
            raise ModemError("Verify the listed SMS before deleting it")
        self._verified = None
        self._listed.pop(slot)
        self._request(f"+CMGD={slot}")
