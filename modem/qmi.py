"""Run modem requests over the modem host's existing libqmi proxy."""

import contextlib
import re
import shlex
import struct
import time
from pathlib import Path

from .audit import digest, event, parameterized, trace
from .outbound import OutboundError, OutboundUnknown
from .ssh import command_deadline


_BRIDGE = Path(__file__).parent / "qmi_bridge" / "qmi-bridge-mips"
_READY = b"QMI1 READY\n"
_CTL = 0
_WDS = 1
_DMS = 2
_NAS = 3
_WMS = 5
_VOICE = 9
_RAW_SEND = 0x0020
_RESPONSE = {_CTL: 1, _WDS: 2, _DMS: 2, _NAS: 2, _WMS: 2, _VOICE: 2}


class ResponseTimeout(TimeoutError):
    """No response bytes arrived after the modem request was sent."""


class ProtocolError(ValueError):
    pass


class Rejected(Exception):
    def __init__(self, code):
        self.code = code


def _tlv(kind, data):
    return struct.pack("<BH", kind, len(data)) + data


def _frame(service, cid, transaction, message, fields):
    layout = "<BBHH" if service == _CTL else "<BHHH"
    body = struct.pack(layout, 0, transaction, message, len(fields)) + fields
    return struct.pack("<BHBBB", 1, 5 + len(body), 0, service, cid) + body


def _fields(raw):
    fields = {}
    while raw:
        if len(raw) < 3:
            raise ProtocolError("Incomplete QMI field")
        kind, length = struct.unpack_from("<BH", raw)
        if length > len(raw) - 3 or kind in fields:
            raise ProtocolError("Invalid QMI field")
        fields[kind] = raw[3 : 3 + length]
        raw = raw[3 + length :]
    return fields


class WMS:
    def __init__(self, channel, timeout, *, attempt=1):
        self.channel = channel
        self.timeout = timeout
        self.attempt = attempt
        self.transaction = 0
        self.clients = {}
        self.indications = []
        self._received = False
        self._wms_ready = False

    def _next_transaction(self, service):
        # CTL uses one byte, even after a long series of WMS reads.
        return self.transaction % (255 if service == _CTL else 65535) + 1

    def _read(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if self._received:
                    raise ProtocolError("Incomplete QMI response")
                raise TimeoutError("QMI response timed out")
            self.channel.settimeout(remaining)
            try:
                chunk = self.channel.recv(size - len(data))
            except (OSError, EOFError) as error:
                if self._received:
                    raise ProtocolError("Incomplete QMI response") from error
                if isinstance(error, TimeoutError):
                    raise ResponseTimeout("QMI response timed out") from None
                raise
            if not chunk:
                if self._received:
                    raise ProtocolError("Incomplete QMI response")
                raise EOFError("QMI proxy closed")
            self._received = True
            data.extend(chunk)
        return data

    @parameterized("qmi.request", lambda self, service, message, fields=b"": {
        "protocol": "qmi", "attempt": self.attempt, "service": service, "message_code": message,
        "transaction": self._next_transaction(service), "payload_id": digest(fields),
        "payload_bytes": len(fields), "timeout": self.timeout,
    })
    def request(self, service, message, fields=b""):
        self.transaction = self._next_transaction(service)
        self.indications.clear()
        self._received = False
        cid = 0 if service == _CTL else self.clients[service]
        deadline = time.monotonic() + self.timeout
        self.channel.settimeout(self.timeout)
        self.channel.sendall(_frame(service, cid, self.transaction, message, fields))
        while True:
            marker, size, direction, src, client = struct.unpack("<BHBBB", self._read(6, deadline))
            if marker != 1 or size < 11:
                raise ProtocolError("Invalid QMI frame")
            body = self._read(size - 5, deadline)
            if (direction, src, client) != (0x80, service, cid):
                continue
            layout = "<BBHH" if service == _CTL else "<BHHH"
            header = struct.calcsize(layout)
            if len(body) < header:
                raise ProtocolError("Incomplete QMI response")
            flags, tx, msg, length = struct.unpack_from(layout, body)
            if service == _VOICE and flags == 4 and msg == 0x003E:
                if length != len(body) - header or len(self.indications) >= 8:
                    raise ProtocolError("Invalid USSD indication")
                self.indications.append((service, msg, _fields(body[header:])))
                continue
            if (flags, tx, msg) != (_RESPONSE[service], self.transaction, message):
                continue
            if length != len(body) - header:
                raise ProtocolError("Invalid QMI response length")
            fields = _fields(body[header:])
            if len(fields.get(2, b"")) != 4:
                raise ProtocolError("Missing QMI result")
            status, code = struct.unpack("<HH", fields[2])
            if status == 1 and code:
                raise Rejected(code)
            if status or code:
                raise ProtocolError("Invalid QMI result")
            return fields

    def _allocate(self, service):
        allocation = self.request(_CTL, 0x0022, _tlv(1, bytes([service]))).get(1, b"")
        if len(allocation) != 2 or allocation[0] != service or allocation[1] in (0, 255):
            raise ProtocolError("Invalid QMI client ID")
        self.clients[service] = allocation[1]

    def ensure_client(self, service):
        if service not in self.clients:
            self._allocate(service)

    def open(self, *, messaging=True):
        self.request(_CTL, 0xFF00, _tlv(1, b"/dev/cdc-wdm0"))
        if messaging:
            self.ensure_messaging()

    def ensure_messaging(self):
        if self._wms_ready:
            return
        self.ensure_client(_WMS)
        routes = self.request(_WMS, 0x0033).get(1, b"")
        if len(routes) < 2 or len(routes) != 2 + 4 * int.from_bytes(routes[:2], "little"):
            raise ProtocolError("Invalid WMS route list")
        self._wms_ready = True

    def subscriber_number(self):
        self.ensure_client(_DMS)
        number = self.request(_DMS, 0x0024).get(1, b"").decode("ascii")
        if re.fullmatch(r"\+?[1-9][0-9]{1,14}", number):
            return "+" + number.lstrip("+")
        return ""

    def close(self):
        self.timeout = min(self.timeout, 2)
        for service, cid in self.clients.items():
            with contextlib.suppress(Exception):
                self.request(_CTL, 0x0023, _tlv(1, bytes([service, cid])))

    @parameterized("qmi.sms.submit", lambda self, pdu, ims: {
        "protocol": "qmi", "ims": ims, "payload_id": digest(pdu),
        "payload_bytes": len(pdu), "timeout": self.timeout,
    })
    def send(self, pdu, ims):
        data = _tlv(1, struct.pack("<BH", 6, len(pdu)) + pdu) + _tlv(0x13, bytes([ims]))
        try:
            fields = self.request(_WMS, _RAW_SEND, data)
            # Some firmware reports success without an optional message ID.
            reference = fields.get(1, b"")
            if len(reference) == 2:
                return str(int.from_bytes(reference, "little"))
            if not reference:
                return ""
            raise ProtocolError("Invalid WMS message ID")
        except Rejected as exc:
            # Report only explicit format, service, or delivery rejections as failures.
            if exc.code in {45, 48, 52, 53, 55, 56, 58, 69, 70, 71, 72, 73}:
                raise OutboundError(f"The modem rejected the message (QMI {exc.code}).") from None
            raise OutboundUnknown("The modem could not confirm submission.") from None
        except Exception:
            raise OutboundUnknown("The modem did not confirm submission.") from None


class _BridgeDiagnostics:
    # Keep remote stderr separate from QMI frames. Never log shell or runtime output.
    _line = re.compile(rb"QMI1 ([a-z_]{1,24}) ([0-9]{1,10}) ([0-9]{1,6})")
    _phases = {
        "start", "connected", "request_received", "request_forwarded", "response_received",
        "connect_failed", "stdin_failed", "proxy_write_failed", "proxy_read_failed", "stdout_failed",
    }

    def __init__(self, attempt):
        self.attempt = attempt
        self.pending = b""
        self.remaining = 2048
        self.seen = set()

    def drain(self, channel):
        # A missing or broken diagnostic stream must not change the modem operation.
        with contextlib.suppress(Exception):
            while self.remaining > 0 and channel.recv_stderr_ready():
                chunk = channel.recv_stderr(self.remaining)
                if not chunk:
                    break
                self.remaining -= len(chunk)
                *lines, self.pending = (self.pending + chunk).split(b"\n")
                for line in lines:
                    self._record(line)

    def _record(self, line):
        match = self._line.fullmatch(line)
        if not match:
            return
        phase = match[1].decode("ascii")
        if phase not in self._phases or phase in self.seen or int(match[3]) > 32768:
            return
        self.seen.add(phase)
        failed = phase.endswith("_failed")
        fields = dict(protocol="qmi", attempt=self.attempt, phase=phase,
                      elapsed_ms=int(match[2]) / 1000, bytes=int(match[3]),
                      status="failed" if failed else "succeeded")
        event("requests", "qmi.bridge", **fields)
        if failed:
            event("error", "qmi.bridge", **fields)


def _wait_for_bridge(channel, deadline):
    # Read only the startup marker. WMS owns every subsequent byte on stdout.
    received = bytearray()
    while len(received) < len(_READY):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("QMI bridge startup timed out")
        channel.settimeout(remaining)
        chunk = channel.recv(len(_READY) - len(received))
        if not chunk:
            raise EOFError("QMI bridge closed before startup completed")
        received.extend(chunk)
        if not _READY.startswith(received):
            raise ProtocolError("Invalid QMI bridge startup marker")


@contextlib.contextmanager
def open_wms(ssh, timeout, device, *, startup_timeout=35, messaging=True, attempt=1):
    # Upload the helper inside a private directory. The shell removes it on exit.
    binary = _BRIDGE.read_bytes()
    if not 0 < len(binary) <= 8 * 1024 * 1024:
        raise ProtocolError("Invalid QMI bridge")
    script = f"""umask 077
case "$(uname -m)" in mips|mips64) ;; *) exit 1 ;; esac
usb_parent() {{
    path=$(readlink -f "$1/device") || return 1
    while [ -n "$path" ]; do
        if [ -r "$path/idVendor" ]; then printf '%s' "$path"; return 0; fi
        path=${{path%/*}}
    done
    return 1
}}
serial=$(readlink -f {shlex.quote(device)}) || exit 1
tty_usb=$(usb_parent "/sys/class/tty/${{serial##*/}}") || exit 1
qmi_usb=$(usb_parent "/sys/class/usbmisc/cdc-wdm0") || exit 1
[ "$tty_usb" = "$qmi_usb" ] || exit 1
tmp=$(mktemp -d /tmp/unifi-sms-qmi.XXXXXX) || exit 1
trap 'rm -f "$tmp/bridge"; rmdir "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
head -c {len(binary)} > "$tmp/bridge" || exit 1
[ "$(wc -c < "$tmp/bridge")" -eq {len(binary)} ] || exit 1
chmod 700 "$tmp/bridge" || exit 1
"$tmp/bridge"
"""
    channel = None
    wms = None
    diagnostics = _BridgeDiagnostics(attempt)
    try:
        # A stalled bridge must not close the SSH lock or the AT fallback.
        channel = ssh.get_transport().open_session(timeout=startup_timeout)
        with command_deadline(channel, startup_timeout) as deadline:
            channel.settimeout(max(0.001, deadline - time.monotonic()))
            with trace("ssh.qmi.start", protocol="ssh", command_type="qmi_bridge",
                       device_id=digest(device), payload_bytes=len(binary), timeout=startup_timeout,
                       attempt=attempt):
                channel.exec_command(script)
                channel.sendall(binary)
            with trace("qmi.ready", protocol="qmi", attempt=attempt):
                _wait_for_bridge(channel, deadline)
        wms = WMS(channel, timeout, attempt=attempt)
        wms.open(messaging=messaging)
        diagnostics.drain(channel)
        yield wms
    finally:
        if wms is not None:
            with contextlib.suppress(Exception):
                wms.close()
        if channel is not None:
            diagnostics.drain(channel)
            if not diagnostics.seen:
                event("requests", "qmi.bridge", protocol="qmi", attempt=attempt,
                      phase="unobserved", status="unavailable")
            with contextlib.suppress(Exception):
                channel.shutdown_write()
            with contextlib.suppress(Exception):
                channel.close()
