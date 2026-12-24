"""Probe QMI and AT responses and restart a supported device over pinned SSH."""

import re
import uuid

from .audit import digest, trace
from .client import ModemClient, ModemDualResponseFailure, ModemError, ModemResponseFailure
from .qmi import ResponseTimeout
from .ssh import BOOT_ID_COMMAND, read_command

SUPPORTED_BOARD = "U-LTE-Pro-EU"


class DeviceRecoveryClient(ModemClient):
    """Keep recovery SSH available when the modem does not answer."""

    def __enter__(self):
        try:
            self._connect()
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def boot_identity(self):
        if self.device_model() != SUPPORTED_BOARD:
            raise ValueError("Automatic recovery is unavailable for this device model.")
        raw = read_command(self._ssh, BOOT_ID_COMMAND, timeout=self.timeout)
        try:
            return str(uuid.UUID(raw.decode("ascii").strip()))
        except (ValueError, UnicodeError):
            raise ValueError("The device boot ID is invalid.") from None

    def status(self):
        boot_id = self.boot_identity()
        try:
            self._probe_qmi()
        except Exception as error:
            qmi_error = error
        else:
            return {"healthy": True, "boot_id": boot_id}
        # Port setup and lock acquisition must succeed before an AT timeout counts.
        self._open_port()
        try:
            lines = self._request("+CMGF?")
        except ModemResponseFailure as error:
            if isinstance(qmi_error, ResponseTimeout) and error.unanswered:
                raise ModemDualResponseFailure(boot_id=boot_id) from None
            raise qmi_error from None
        if not any(re.fullmatch(r"\+CMGF:\s*[01]", line) for line in lines):
            raise ModemError("The modem returned an invalid status response.")
        return {"healthy": True, "boot_id": boot_id}

    def reboot(self, *, expected_boot_id):
        boot_id = str(uuid.UUID(expected_boot_id))
        # The model and boot ID are checked again in the command that invokes reboot.
        command = (
            "test \"$(sed -n '/^board.name=/{s/^board.name=//;p;q;}' /etc/board.info)\" "
            f"= {SUPPORTED_BOARD} && test \"$(cat /proc/sys/kernel/random/boot_id)\" = {boot_id} "
            "&& test -x /sbin/reboot && /sbin/reboot"
        )
        with trace("ssh.reboot", protocol="ssh", command_type="reboot", command="/sbin/reboot",
                   boot_id=digest(boot_id),
                   endpoint_id=digest(self.host), port=self.port, timeout=self.timeout):
            read_command(self._ssh, command, timeout=self.timeout)
        return True
