"""Read received 3GPP messages and delete verified slots over QMI WMS."""

import struct

from .qmi import ProtocolError, Rejected, _tlv


_WMS = 5
_RAW_READ = 0x0022
_DELETE = 0x0024
_LIST = 0x0031
_RECEIVED_TAGS = (0, 1)
_MODE = b"\x01"
_NO_ENTRY = 50


class QmiStorage:
    """Use one WMS session and storage for a list/read/delete import cycle.

    Deletion requires a complete listing from this instance and an unchanged
    received PDU on the final read. Each slot permits one delete request per instance.
    The caller must hold the modem lock and archive the PDU before deletion.
    """

    def __init__(self, wms, storage):
        if storage not in ("SM", "ME"):
            raise ValueError("Storage must be SM or ME")
        self._wms = wms
        self._storage = {"SM": b"\x00", "ME": b"\x01"}[storage]
        self._listed = {}
        self._delete_attempted = set()

    @staticmethod
    def _slot(slot):
        if not isinstance(slot, int) or isinstance(slot, bool) or not 0 <= slot <= 0xFFFFFFFF:
            raise ValueError("Slot must be an unsigned 32-bit integer")
        return slot

    def _read_pdu(self, slot):
        fields = _tlv(1, self._storage + struct.pack("<I", slot)) + _tlv(0x10, _MODE)
        try:
            response = self._wms.request(_WMS, _RAW_READ, fields)
        except Rejected as exc:
            if exc.code == _NO_ENTRY:
                return None
            raise
        raw = response.get(1, b"")
        if len(raw) < 4:
            raise ProtocolError("Missing WMS raw message data")
        tag, message_format, length = struct.unpack_from("<BBH", raw)
        if tag not in _RECEIVED_TAGS:
            raise ProtocolError("WMS slot does not contain a received message")
        if message_format != 6 or not length or length != len(raw) - 4:
            raise ProtocolError("Invalid WMS raw message data")
        return raw[4:].hex().upper()

    def list_pdus(self) -> dict[int, str]:
        """Return received PDUs keyed by QMI slot; reject an incomplete listing."""
        self._listed = {}
        slots = set()
        for tag in _RECEIVED_TAGS:
            # Some firmware requires an explicit tag even though QMI makes it optional.
            fields = (
                _tlv(1, self._storage)
                + _tlv(0x11, bytes([tag]))
                + _tlv(0x12, _MODE)
            )
            raw = self._wms.request(_WMS, _LIST, fields).get(1, b"")
            if len(raw) < 4:
                raise ProtocolError("Missing WMS message list")
            count = struct.unpack_from("<I", raw)[0]
            if len(raw) != 4 + 5 * count:
                raise ProtocolError("Invalid WMS message list length")
            for offset in range(4, len(raw), 5):
                slot, listed_tag = struct.unpack_from("<IB", raw, offset)
                if listed_tag != tag or slot in slots:
                    raise ProtocolError("Invalid or duplicate WMS message slot")
                slots.add(slot)
        found = {}
        for slot in sorted(slots):
            pdu = self._read_pdu(slot)
            if pdu is None:
                raise ProtocolError("WMS message disappeared during listing")
            found[slot] = pdu
        self._listed = found.copy()
        return found

    def read_pdu(self, slot: int) -> str | None:
        """Read a received slot; return None only for an explicit no-entry result."""
        return self._read_pdu(self._slot(slot))

    def delete(self, slot: int) -> None:
        """Recheck and delete one listed slot once; never retry a failed request."""
        slot = self._slot(slot)
        expected = self._listed.pop(slot, None)
        if expected is None or slot in self._delete_attempted:
            raise ProtocolError("WMS slot has no listed PDU to verify")
        if self._read_pdu(slot) != expected:
            raise ProtocolError("WMS message changed before deletion")
        # The index must always be present: omitting it would select broad deletion.
        fields = (
            _tlv(1, self._storage)
            + _tlv(0x10, struct.pack("<I", slot))
            + _tlv(0x12, _MODE)
        )
        self._delete_attempted.add(slot)
        self._wms.request(_WMS, _DELETE, fields)
