"""Submit one-step USSD requests through the QMI Voice service."""

import contextlib

from .audit import digest, parameterized
from .balance import BalanceReplyTimeout, ussd_code
from .outbound import OutboundError, OutboundUnknown
from .qmi import ProtocolError, Rejected, _tlv


_VOICE = 9
_SUPPORTED = 0x001E
_REGISTER = 0x0003
_ORIGINATE = 0x003A
_CANCEL = 0x003C
_USSD = 0x003E


class USSDUnavailable(OutboundError):
    """Preparation failed before submission; another transport is safe."""


def prepare_ussd(wms):
    """Verify Voice support without submitting a carrier request.

    Raise USSDUnavailable when support cannot be established. The caller owns
    the WMS connection and releases its allocated clients on every exit path.
    """
    try:
        wms.ensure_client(_VOICE)
        raw = wms.request(_VOICE, _SUPPORTED).get(0x10, b"")
        if len(raw) < 2 or int.from_bytes(raw[:2], "little") != len(raw) - 2:
            raise ProtocolError("Invalid Voice supported-message list")
        mask = raw[2:]
        for message in (_REGISTER, _ORIGINATE, _CANCEL):
            index, bit = divmod(message, 8)
            if index >= len(mask) or not mask[index] & (1 << bit):
                raise ProtocolError("Required Voice USSD message is unavailable")
        # Registration is scoped to this client, which the caller releases.
        wms.request(_VOICE, _REGISTER, _tlv(0x16, b"\x01"))
    except Exception:
        raise USSDUnavailable("QMI USSD is unavailable before submission.") from None


def _text(fields, data_kind, utf16_kind):
    try:
        if utf16_kind in fields:
            raw = fields[utf16_kind]
            if not raw or len(raw) != 1 + raw[0] * 2:
                raise ValueError
            text = raw[1:].decode("utf-16-le")
        elif data_kind in fields:
            raw = fields[data_kind]
            if len(raw) < 2 or len(raw) != 2 + raw[1]:
                raise ValueError
            if raw[0] == 1:
                text = raw[2:].decode("ascii")
            elif raw[0] == 3:
                # The USS Data UCS2 payload uses network byte order. The
                # separate UTF16 array above uses QMI's little-endian order.
                text = raw[2:].decode("utf-16-be")
            else:
                raise ValueError
        else:
            return None
        if "\ufffd" in text or any(ord(char) < 32 and char not in "\r\n\t" for char in text):
            raise ValueError
        return text or None
    except (ValueError, UnicodeError):
        raise OutboundError("Invalid or unsupported USSD response.") from None


@parameterized("qmi.ussd", lambda wms, code, timeout, *, sms_reply=False, on_start=None: {
    "protocol": "qmi", "command_id": digest(code), "timeout": timeout,
    "sms_reply": sms_reply,
})
def request_ussd(wms, code, timeout, *, sms_reply=False, on_start=None):
    """Submit once after preparation and the caller's final SIM check.

    A write failure may still reach the modem. No exception from this function
    authorizes a fallback or replay. An acknowledged SMS-reply request returns
    None without cancelling the carrier's pending SMS.
    """
    wire = ussd_code(code).encode("ascii")
    fields = _tlv(1, bytes([1, len(wire)]) + wire)
    if on_start and not on_start():
        return None
    previous_timeout = wms.timeout
    preserve_sms_reply = False
    try:
        wms.timeout = timeout
        result = wms.request(_VOICE, _ORIGINATE, fields)
        indications = getattr(wms, "indications", ())
        reply = None
        for service, message, indication in indications:
            if (service, message) != (_VOICE, _USSD):
                continue
            action = indication.get(1)
            if action == b"\x02":
                raise OutboundError("The carrier requires an interactive USSD session.")
            if action not in (b"\x00", b"\x01"):
                raise OutboundError("Invalid or unsupported USSD response.")
            reply = _text(indication, 0x10, 0x11)
        if sms_reply:
            preserve_sms_reply = True
            return None
        return _text(result, 0x12, 0x16) if reply is None else reply
    except Rejected as exc:
        if exc.code in {45, 48, 71, 94}:
            raise OutboundError(f"The modem rejected the USSD request (QMI {exc.code}).") from None
        raise OutboundUnknown("The modem did not confirm the USSD result.") from None
    except (OutboundError, OutboundUnknown):
        raise
    except TimeoutError:
        error = OutboundUnknown if sms_reply else BalanceReplyTimeout
        raise error("The modem did not confirm the USSD result.") from None
    except Exception:
        raise OutboundUnknown("The modem did not confirm the USSD result.") from None
    finally:
        if not preserve_sms_reply:
            with contextlib.suppress(Exception):
                wms.timeout = min(previous_timeout, 5)
                wms.request(_VOICE, _CANCEL)
        wms.timeout = previous_timeout
