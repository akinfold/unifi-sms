"""Read short SSH commands within a wall-clock deadline."""

import threading
import time
from contextlib import contextmanager

from .audit import digest, parameterized
from .lte_statistics import TRAFFIC_COMMAND

MODEL_COMMAND = "sed -n '/^board.name=/{s/^board.name=//;p;q;}' /etc/board.info | cut -c 1-128"
HOSTNAME_COMMAND = "hostname | cut -c 1-128"
BOOT_ID_COMMAND = "cat /proc/sys/kernel/random/boot_id"
_COMMAND_TYPES = {
    MODEL_COMMAND: "read_model",
    HOSTNAME_COMMAND: "read_hostname",
    BOOT_ID_COMMAND: "read_boot_id",
    TRAFFIC_COMMAND: "read_traffic_counters",
}


class SSHCommandError(ValueError):
    def __init__(self, message="", *, exit_code=None):
        super().__init__(message)
        self.exit_code = exit_code


@contextmanager
def command_deadline(ssh, timeout):
    """Close the SSH transport if any command operation exceeds the total deadline."""
    deadline = time.monotonic() + timeout
    expired = threading.Event()

    def expire():
        expired.set()
        # Closing the transport also interrupts an unanswered exec request.
        ssh.close()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        yield deadline
    except Exception:
        if expired.is_set() or time.monotonic() >= deadline:
            if not expired.is_set():
                expire()
            raise TimeoutError("SSH command timed out") from None
        raise
    finally:
        if time.monotonic() >= deadline and not expired.is_set():
            expire()
        timer.cancel()
        timer.join()
        if expired.is_set():
            raise TimeoutError("SSH command timed out") from None


@parameterized("ssh.command", lambda ssh, command, *, timeout, limit=256: {
    "protocol": "ssh", "command_type": _COMMAND_TYPES.get(command, "custom"),
    "command_id": digest(command), "timeout": timeout, "response_limit": limit,
})
def read_command(ssh, command, *, timeout, limit=256):
    """Return bounded stdout after EOF and exit status arrive before the deadline."""
    with command_deadline(ssh, timeout) as deadline:
        channel = None
        try:
            transport = ssh.get_transport()
            channel = transport.open_session(timeout=max(0.001, deadline - time.monotonic()))
            channel.settimeout(max(0.001, deadline - time.monotonic()))
            channel.exec_command(command)
            output = bytearray()
            received = 0
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("SSH command timed out")
                progress = False
                for ready, receive, keep in (
                    (channel.recv_ready, channel.recv, True),
                    (channel.recv_stderr_ready, channel.recv_stderr, False),
                ):
                    if ready():
                        chunk = receive(min(4096, limit + 1 - received))
                        received += len(chunk)
                        if received > limit:
                            raise SSHCommandError("SSH command output exceeds limit")
                        if keep:
                            output.extend(chunk)
                        progress = True
                if channel.eof_received and not channel.recv_ready() and not channel.recv_stderr_ready():
                    if channel.exit_status_ready():
                        exit_code = channel.recv_exit_status()
                        if exit_code != 0:
                            raise SSHCommandError("SSH command failed", exit_code=exit_code)
                        return bytes(output)
                if channel.closed:
                    raise SSHCommandError("SSH command closed without a complete result")
                if not progress:
                    time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        finally:
            if channel is not None:
                channel.close()
