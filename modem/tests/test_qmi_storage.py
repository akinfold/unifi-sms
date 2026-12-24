import struct
import unittest
from unittest.mock import Mock

from modem.qmi import ProtocolError, Rejected, _fields
from modem.qmi_storage import QmiStorage


def listing(*entries):
    return {1: struct.pack("<I", len(entries)) + b"".join(
        struct.pack("<IB", slot, tag) for slot, tag in entries
    )}


def message(pdu=b"\x00\x11\xAB", *, tag=1, message_format=6):
    return {1: struct.pack("<BBH", tag, message_format, len(pdu)) + pdu}


class QmiStorageTests(unittest.TestCase):
    def storage(self, responses, storage="SM"):
        wms = Mock()
        wms.request.side_effect = responses
        return QmiStorage(wms, storage), wms

    def assert_request(self, wms, position, message_id, fields):
        service, message, encoded = wms.request.call_args_list[position].args
        self.assertEqual((service, message), (5, message_id))
        self.assertEqual(_fields(encoded), fields)

    def test_both_storages_list_received_tags_with_explicit_mode(self):
        for storage, storage_id in (("SM", b"\x00"), ("ME", b"\x01")):
            with self.subTest(storage=storage):
                client, wms = self.storage([
                    listing((7, 0)), listing((2, 1)), message(tag=1),
                    message(b"\x00\x22", tag=0),
                ], storage)
                self.assertEqual(client.list_pdus(), {2: "0011AB", 7: "0022"})
                for position, tag in enumerate((0, 1)):
                    self.assert_request(wms, position, 0x31, {
                        1: storage_id, 0x11: bytes([tag]), 0x12: b"\x01",
                    })
                for position, slot in enumerate((2, 7), start=2):
                    self.assert_request(wms, position, 0x22, {
                        1: storage_id + struct.pack("<I", slot), 0x10: b"\x01",
                    })

    def test_empty_storage_requires_both_complete_lists(self):
        client, wms = self.storage([listing(), listing()])
        self.assertEqual(client.list_pdus(), {})
        self.assertEqual(wms.request.call_count, 2)

    def test_invalid_storage_is_rejected_before_io(self):
        wms = Mock()
        for storage in ("", "MT", "sm", 0, None, [], True):
            with self.subTest(storage=storage), self.assertRaises(ValueError):
                QmiStorage(wms, storage)
        wms.request.assert_not_called()

    def test_invalid_slots_are_rejected_before_io(self):
        client, wms = self.storage([])
        for slot in (-1, 0x100000000, True, False, 1.0, "1", None):
            for operation in (client.read_pdu, client.delete):
                with self.subTest(slot=slot, operation=operation), self.assertRaises(ValueError):
                    operation(slot)
        wms.request.assert_not_called()

    def test_slot_boundaries_are_encoded_without_truncation(self):
        for slot in (0, 0xFFFFFFFF):
            with self.subTest(slot=slot):
                client, wms = self.storage([message()])
                self.assertEqual(client.read_pdu(slot), "0011AB")
                self.assert_request(wms, 0, 0x22, {
                    1: b"\x00" + struct.pack("<I", slot), 0x10: b"\x01",
                })

    def test_only_explicit_no_entry_is_missing(self):
        client, wms = self.storage([Rejected(50)])
        self.assertIsNone(client.read_pdu(2))
        self.assertEqual(wms.request.call_count, 1)
        for error in (Rejected(49), Rejected(51), Rejected(52), TimeoutError(), ProtocolError()):
            with self.subTest(error=error):
                client, wms = self.storage([error])
                with self.assertRaises(type(error)):
                    client.read_pdu(2)
                self.assertEqual(wms.request.call_count, 1)

    def test_raw_read_rejects_missing_truncated_empty_or_trailing_data(self):
        for response in (
            {}, {1: b""}, {1: b"\x01\x06\x01"},
            {1: b"\x01\x06\x00\x00"},
            {1: b"\x01\x06\x02\x00\x00"},
            {1: b"\x01\x06\x01\x00\x00\x11"},
        ):
            with self.subTest(response=response):
                client, wms = self.storage([response])
                with self.assertRaises(ProtocolError):
                    client.read_pdu(2)
                self.assertEqual(wms.request.call_count, 1)

    def test_raw_read_rejects_nonreceived_tags_and_non_3gpp_formats(self):
        for response in (
            message(tag=2), message(tag=3), message(tag=255),
            message(message_format=0), message(message_format=7),
            message(message_format=8),
        ):
            with self.subTest(response=response):
                client, wms = self.storage([response])
                with self.assertRaises(ProtocolError):
                    client.read_pdu(2)
                self.assertEqual(wms.request.call_count, 1)

    def test_malformed_lists_fail_before_any_slot_read(self):
        for response in (
            {}, {1: b""}, {1: b"\x00\x00\x00"},
            {1: struct.pack("<I", 1)},
            {1: struct.pack("<I", 0) + b"\x00"},
            {1: struct.pack("<I", 0xFFFFFFFF)},
            listing((2, 1)), listing((2, 2)), listing((2, 255)),
            listing((2, 0), (2, 0)),
        ):
            with self.subTest(response=response):
                client, wms = self.storage([response])
                with self.assertRaises(ProtocolError):
                    client.list_pdus()
                self.assertEqual(wms.request.call_count, 1)

    def test_duplicate_slots_across_tag_lists_fail_before_reads(self):
        client, wms = self.storage([listing((2, 0)), listing((2, 1))])
        with self.assertRaises(ProtocolError):
            client.list_pdus()
        self.assertEqual(wms.request.call_count, 2)

    def test_incomplete_listing_never_authorizes_deletion(self):
        for final_response in ({}, Rejected(50), message(tag=2), TimeoutError()):
            with self.subTest(final_response=final_response):
                client, wms = self.storage([
                    listing((2, 0), (3, 0)), listing(), message(), final_response,
                ])
                with self.assertRaises((ProtocolError, TimeoutError)):
                    client.list_pdus()
                before = wms.request.call_count
                with self.assertRaises(ProtocolError):
                    client.delete(2)
                self.assertEqual(wms.request.call_count, before)

    def test_read_without_listing_does_not_authorize_delete(self):
        client, wms = self.storage([message()])
        self.assertEqual(client.read_pdu(2), "0011AB")
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 1)

    def test_delete_rereads_then_sends_only_one_indexed_request(self):
        for storage, storage_id in (("SM", b"\x00"), ("ME", b"\x01")):
            with self.subTest(storage=storage):
                client, wms = self.storage([
                    listing(), listing((0, 1)), message(), message(tag=0), {},
                ], storage)
                self.assertEqual(client.list_pdus(), {0: "0011AB"})
                client.delete(0)
                self.assert_request(wms, 3, 0x22, {
                    1: storage_id + struct.pack("<I", 0), 0x10: b"\x01",
                })
                self.assert_request(wms, 4, 0x24, {
                    1: storage_id, 0x10: struct.pack("<I", 0), 0x12: b"\x01",
                })
                with self.assertRaises(ProtocolError):
                    client.delete(0)
                self.assertEqual(wms.request.call_count, 5)

    def test_delete_rejects_different_slot_without_io(self):
        client, wms = self.storage([listing((2, 0)), listing(), message()])
        client.list_pdus()
        with self.assertRaises(ProtocolError):
            client.delete(3)
        self.assertEqual(wms.request.call_count, 3)

    def test_changed_missing_outgoing_or_malformed_slot_is_never_deleted(self):
        for final_response in (
            message(b"\x00\x22"), Rejected(50), message(tag=2),
            message(tag=3), {}, TimeoutError(), Rejected(52),
        ):
            with self.subTest(final_response=final_response):
                client, wms = self.storage([
                    listing((2, 0)), listing(), message(), final_response,
                ])
                client.list_pdus()
                with self.assertRaises((ProtocolError, TimeoutError, Rejected)):
                    client.delete(2)
                with self.assertRaises(ProtocolError):
                    client.delete(2)
                self.assertEqual(wms.request.call_count, 4)

    def test_delete_failure_or_timeout_is_not_replayed(self):
        for error in (Rejected(52), TimeoutError(), ProtocolError("Incomplete result")):
            with self.subTest(error=error):
                client, wms = self.storage([
                    listing((2, 0)), listing(), message(), message(), error,
                ])
                client.list_pdus()
                with self.assertRaises(type(error)):
                    client.delete(2)
                with self.assertRaises(ProtocolError):
                    client.delete(2)
                self.assertEqual(wms.request.call_count, 5)
                deletes = [args for args in wms.request.call_args_list if args.args[1] == 0x24]
                self.assertEqual(len(deletes), 1)

    def test_new_listing_does_not_rearm_an_ambiguous_delete(self):
        client, wms = self.storage([
            listing((2, 0)), listing(), message(), message(), TimeoutError(),
            listing((2, 0)), listing(), message(),
        ])
        client.list_pdus()
        with self.assertRaises(TimeoutError):
            client.delete(2)
        self.assertEqual(client.list_pdus(), {2: "0011AB"})
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 8)

    def test_read_does_not_replace_listed_pdu_for_deletion(self):
        client, wms = self.storage([
            listing((2, 0)), listing(), message(),
            message(b"\x00\x22"), message(b"\x00\x22"),
        ])
        client.list_pdus()
        self.assertEqual(client.read_pdu(2), "0022")
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 5)

    def test_returned_listing_cannot_change_delete_verification(self):
        client, wms = self.storage([
            listing((2, 0)), listing(), message(), message(b"\x00\x22"),
        ])
        pdus = client.list_pdus()
        pdus[2] = "0022"
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 4)

    def test_new_failed_listing_invalidates_previous_snapshot(self):
        client, wms = self.storage([
            listing((2, 0)), listing(), message(), TimeoutError(),
        ])
        client.list_pdus()
        with self.assertRaises(TimeoutError):
            client.list_pdus()
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 4)

    def test_completed_new_listing_replaces_previous_snapshot(self):
        client, wms = self.storage([
            listing((2, 0)), listing(), message(), listing(), listing(),
        ])
        client.list_pdus()
        self.assertEqual(client.list_pdus(), {})
        with self.assertRaises(ProtocolError):
            client.delete(2)
        self.assertEqual(wms.request.call_count, 5)
