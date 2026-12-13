"""Record bounded integration metadata without retaining protocol payloads."""

import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from functools import wraps

from inbox.audit import digest, event


def failure_fields(error):
    reason = "operation_failed"
    if isinstance(error, TimeoutError):
        reason = "timeout"
    elif isinstance(error, ssl.SSLError):
        reason = "tls_failed"
    elif isinstance(error, smtplib.SMTPAuthenticationError):
        reason = "authentication_failed"
    elif isinstance(error, smtplib.SMTPRecipientsRefused):
        reason = "recipient_rejected"
    elif isinstance(error, smtplib.SMTPSenderRefused):
        reason = "sender_rejected"
    elif isinstance(error, smtplib.SMTPNotSupportedError):
        reason = "unsupported"
    elif type(error).__name__ == "_SMTPNotAccepted":
        reason = "not_accepted"
    elif type(error).__name__ in {"LifetimeTimeout", "Timeout"}:
        reason = "timeout"
    elif type(error).__name__ == "NXDOMAIN":
        reason = "dns_not_found"
    elif type(error).__name__ == "NoAnswer":
        reason = "dns_no_answer"
    elif type(error).__name__ == "NoNameservers":
        reason = "dns_unavailable"
    elif isinstance(error, OSError):
        reason = "network_failed"
    elif type(error).__name__ in {"AuthenticationException", "BadAuthenticationType"}:
        reason = "authentication_failed"
    elif type(error).__name__ in {"BadHostKeyException", "SSHException"}:
        reason = "ssh_failed"
    elif type(error).__name__ in {"ATRejected", "Rejected"}:
        reason = "command_rejected"
    elif type(error).__name__ in {"ProtocolError", "SSHCommandError"}:
        reason = "invalid_response"
    cause = getattr(error, "reason", None)
    if isinstance(cause, ssl.SSLError):
        reason = "tls_failed"
    elif isinstance(cause, TimeoutError):
        reason = "timeout"
    fields = {"reason": reason, "exception": error}
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        codes = sorted({result[0] for result in error.recipients.values()
                        if isinstance(result, (tuple, list)) and result and isinstance(result[0], int)})
        if codes:
            fields["status_code"] = codes[0] if len(codes) == 1 else codes
    for attribute in ("code", "status", "smtp_code", "errno"):
        code = getattr(error, attribute, None)
        if isinstance(code, int) and not isinstance(code, bool):
            fields["status_code"] = code
            break
    exit_code = getattr(error, "exit_code", None)
    if isinstance(exit_code, int):
        fields["exit_code"] = exit_code
    if type(error).__name__ == "ATRejected":
        match = re.fullmatch(r"\+(?:CMS|CME) ERROR:\s*(\d{1,5})", str(error))
        if match:
            fields["status_code"] = int(match[1])
    return fields


@contextmanager
def trace(action, *, started=None, **fields):
    if started is None:
        started = time.monotonic()
    event("requests", action, status="started", **fields)
    try:
        yield
    except Exception as error:
        result = {**fields, **failure_fields(error), "status": "failed",
                  "duration_ms": round((time.monotonic() - started) * 1000, 3)}
        event("requests", action, **result)
        event("error", action, **result)
        raise
    else:
        event("requests", action, status="succeeded",
              duration_ms=round((time.monotonic() - started) * 1000, 3), **fields)


def parameterized(action, fields):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with trace(action, **fields(*args, **kwargs)):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def at_fields(command):
    match = re.match(r"^([+!][A-Z]+)", command)
    opcode = match[1] if match else "unknown"
    known = {"+CCID", "+CIMI", "+CUSD", "+CRSM", "+CSCA", "+CMGS", "+CSCS",
             "+CNUM", "+CMGF", "+CPMS", "+CMGL", "+CMGR", "+CMGD", "!GSTATUS"}
    fields = {"protocol": "at", "command_type": opcode if opcode in known else "unknown"}
    if opcode in {"+CMGR", "+CMGD"} and re.fullmatch(r"\+CMG[RD]=\d+", command):
        fields["slot"] = int(command.partition("=")[2])
    elif command in {'+CPMS="SM"', '+CPMS="ME"'}:
        fields["storage"] = command.split('"')[1]
    if command.endswith("=?"):
        fields["command_mode"] = "test"
    elif command.endswith("?"):
        fields["command_mode"] = "query"
    elif "=" in command:
        fields["command_mode"] = "set"
    else:
        fields["command_mode"] = "execute"
    if re.fullmatch(r"\+CMGF=[01]", command):
        fields["mode"] = int(command[-1])
    elif re.fullmatch(r"\+CMGL=[0-4]", command):
        fields["mode"] = int(command[-1])
    elif re.fullmatch(r'\+CSCS="[A-Z0-9_-]{1,20}"', command):
        fields["charset"] = command.split('"')[1]
    elif re.fullmatch(r"\+CRSM=\d{1,5},\d{1,5},\d{1,3},\d{1,3},\d{1,3}", command):
        for name, value in zip(("sim_operation", "file_id", "p1", "p2", "length"), command.partition("=")[2].split(",")):
            fields[name] = int(value)
    fields["command_id"] = digest(command)
    return fields


def at_rejection(error_type, message, response):
    error = error_type(message)
    match = re.fullmatch(r"\+(?:CMS|CME) ERROR:\s*(\d{1,5})", response)
    if match:
        error.code = int(match[1])
    return error


def smtp_fields(config, *, purpose, recipients=None):
    return {"protocol": "smtp", "purpose": purpose, "endpoint_id": digest(config["host"]),
            "port": config["port"], "security": config["security"], "timeout": 10,
            "username_id": digest(config["username"]), "sender_id": digest(config["from_email"]),
            "recipient_id": digest(recipients if recipients is not None else config.get("recipients", ""))}
