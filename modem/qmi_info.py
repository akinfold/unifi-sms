"""Read modem identity and LTE measurements through the QMI proxy."""

import hashlib
import re
import struct

from .lte_statistics import _METRIC_RANGES
from .qmi import ProtocolError, _DMS, _NAS, _WDS, _WMS, _tlv


def operating_mode(wms):
    """Check that the allocated DMS client gets a complete status reply."""
    mode = wms.request(_DMS, 0x002D).get(1, b"")
    if len(mode) != 1:
        raise ProtocolError("Invalid DMS operating mode")
    return mode[0]


def sim_identity(wms):
    wms.ensure_client(_DMS)
    raw = wms.request(_DMS, 0x003C).get(1, b"")
    match = re.fullmatch(rb"([0-9]{18,22})[Ff]?", raw)
    if not match:
        raise ProtocolError("Invalid DMS ICCID")
    return hashlib.sha256(match[1]).hexdigest()


def home_network(wms):
    wms.ensure_client(_NAS)
    fields = wms.request(_NAS, 0x0025)
    home = fields.get(1, b"")
    # MCC and MNC are integers. Require the PCS digit flag to preserve leading zeroes.
    flags = fields.get(0x12)
    if len(home) < 5 or len(home) != 5 + home[4] or flags not in (b"\1\0", b"\1\1"):
        raise ProtocolError("Missing or ambiguous NAS home network")
    mcc, mnc = struct.unpack_from("<HH", home)
    width = 2 + flags[1]
    if not 1 <= mcc <= 999 or mnc >= 10 ** width:
        raise ProtocolError("Invalid NAS home network")
    return f"{mcc:03d}{mnc:0{width}d}"


def carrier_name(wms):
    wms.ensure_client(_NAS)
    raw = wms.request(_NAS, 0x0039).get(0x10, b"")
    if len(raw) < 3 or len(raw) != 2 + raw[1]:
        raise ProtocolError("Invalid NAS service provider name")
    name = raw[2:].decode("utf-8").strip()
    if not name or not name.isprintable():
        raise ProtocolError("Invalid NAS service provider name")
    return name


def sms_center(wms):
    wms.ensure_messaging()
    raw = wms.request(_WMS, 0x0034).get(1, b"")
    if len(raw) < 5 or raw[:3] not in (b"129", b"145", b"161") or len(raw) != 4 + raw[3]:
        raise ProtocolError("Invalid WMS SMS center address")
    match = re.fullmatch(rb"(\+?)([0-9]{1,20})", raw[4:])
    if not match:
        raise ProtocolError("Invalid WMS SMS center number")
    return match[2].decode("ascii"), 145 if match[1] else int(raw[:3])


def signal_quality(wms):
    wms.ensure_client(_NAS)
    serving = wms.request(_NAS, 0x0024).get(1, b"")
    if len(serving) < 5 or len(serving) != 5 + serving[4]:
        raise ProtocolError("Invalid NAS serving system")
    if serving[0] != 1 or serving[2] != 1 or 8 not in serving[5:]:
        return {}
    raw = wms.request(_NAS, 0x004F).get(0x14, b"")
    if len(raw) != 6:
        raise ProtocolError("Missing NAS LTE signal information")
    _, rsrq, rsrp, snr = struct.unpack("<bbhh", raw)
    values = {"rsrp": float(rsrp), "rsrq": float(rsrq), "sinr": snr / 10}
    return {key: value for key, value in values.items()
            if _METRIC_RANGES[key][0] <= value <= _METRIC_RANGES[key][1]}


def traffic_counters(wms):
    """Read current-call WDS byte counters without changing the data connection."""
    wms.ensure_client(_WDS)

    def connected():
        status = wms.request(_WDS, 0x0022).get(1, b"")
        if status not in (b"\1", b"\2", b"\3", b"\4"):
            raise ProtocolError("Invalid WDS packet service status")
        return status == b"\2"

    if not connected():
        return None
    # Request current RX/TX bytes only; last-call TLVs describe a different call.
    fields = wms.request(_WDS, 0x0024, _tlv(1, struct.pack("<I", 0xC0)))
    rx, tx = fields.get(0x1A, b""), fields.get(0x19, b"")
    if len(rx) != 8 or len(tx) != 8:
        raise ProtocolError("Missing WDS byte counters")
    rx, tx = int.from_bytes(rx, "little"), int.from_bytes(tx, "little")
    if max(rx, tx) == 2**64 - 1:
        raise ProtocolError("Unavailable WDS byte counters")
    if not connected():
        return None
    return "qmi-wds:/dev/cdc-wdm0:64", rx, tx
