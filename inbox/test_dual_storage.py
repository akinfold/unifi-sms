"""Exercise archive and cleanup boundaries across independent modem stores."""

import hashlib
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from django.db import OperationalError, connection
from django.test import TransactionTestCase, override_settings
from modem.tests.test_pdu import make_pdu

from .connection import get_connection
from .models import Installation, Message, Receipt, SyncStatus
from .sms_service import delete_message
from .sync import archive, sync_once
from .test_helpers import seed_connection


def text_pdu(text):
    return make_pdu(text.encode("utf-16-be"), dcs=8)


def segment(part, text):
    header = bytes.fromhex("050003AB02") + bytes([part])
    return make_pdu(header + text.encode("utf-16-be"), dcs=8, first=0x40)


class DualStorageTests(TransactionTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=Path(directory)))
        seed_connection()
        Installation.objects.create(pk=1, completed=True)
        self.sim = MagicMock()
        self.sim.__enter__.return_value = self.sim
        self.sim.__exit__.return_value = False
        self.memory = self.sim.sms_storage.return_value
        self.factory = MagicMock(return_value=self.sim)
        self.forward = self.enterContext(patch("inbox.sync.queue_forward"))
        self.webhook = self.enterContext(patch("inbox.sync.queue_webhook"))
        self.enterContext(patch("inbox.sync._sample_statistics"))
        self.a, self.b = text_pdu("First"), text_pdu("Second")
        self.slots(self.sim, {})
        self.slots(self.memory, {})

    @staticmethod
    def slots(store, pdus):
        store.list_pdus.return_value = pdus
        store.read_pdu.side_effect = pdus.get

    @staticmethod
    def source(name):
        config = get_connection()
        return hashlib.sha256(f"{config.host}:{config.port}:{config.device}:{name}".encode()).hexdigest()

    def scan(self, state="ok"):
        sync_once(self.factory)
        self.assertEqual(SyncStatus.objects.get().state, state)

    def test_equal_slot_numbers_hold_independent_messages_committed_before_delete(self):
        self.slots(self.sim, {7: self.a})
        self.slots(self.memory, {7: self.b})

        def before_delete(slot):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(slot, 7)
            receipt = Receipt.objects.get(source=self.source("ME"))
            self.assertEqual((receipt.pdu, receipt.message.text), (self.b, "Second"))
            self.assertIsNone(receipt.cleared_at)
            self.assertIsNotNone(Receipt.objects.get(source=self.source("SM")).cleared_at)
            self.memory.read_pdu.assert_called_once_with(7)

        self.memory.delete.side_effect = before_delete
        self.scan()
        self.sim.sms_storage.assert_called_once_with("ME")
        self.sim.delete.assert_called_once_with(7)
        self.memory.delete.assert_called_once_with(7)
        self.assertEqual(Message.objects.count(), 2)
        self.assertEqual(Receipt.objects.filter(cleared_at__isnull=False).count(), 2)

    def test_identical_copies_share_delivery_but_cleanup_is_independent(self):
        self.slots(self.sim, {0: self.a})
        self.slots(self.memory, {0: self.a})
        self.memory.delete.side_effect = TimeoutError()
        self.scan("error")
        message = Message.objects.get()
        self.assertEqual(message.receipts.count(), 2)
        pending = message.receipts.get(cleared_at__isnull=True)
        self.assertEqual(pending.source, self.source("ME"))
        self.slots(self.sim, {})
        self.memory.list_pdus.side_effect = TimeoutError()
        self.scan("error")
        pending.refresh_from_db()
        self.assertIsNone(pending.cleared_at)
        self.memory.delete.assert_called_once_with(0)
        self.memory.list_pdus.side_effect = None
        self.memory.delete.side_effect = None
        self.slots(self.memory, {9: self.a})
        self.scan()
        self.assertEqual(self.memory.delete.call_args_list, [call(0), call(9)])
        self.assertFalse(message.receipts.filter(cleared_at__isnull=True).exists())
        self.forward.assert_called_once_with(message)
        self.webhook.assert_called_once_with(message)

    def test_unconfirmed_memory_deletion_is_reconciled_only_on_a_complete_memory_scan(self):
        self.slots(self.memory, {0: self.a})
        self.memory.delete.side_effect = TimeoutError()
        self.scan("error")
        self.assertIsNone(Receipt.objects.get().cleared_at)
        self.slots(self.memory, {})
        self.scan()
        self.assertIsNotNone(Receipt.objects.get().cleared_at)
        self.memory.delete.assert_called_once_with(0)
        self.sim.delete.assert_not_called()

    def test_replay_in_other_store_keeps_the_archive_tombstone(self):
        self.slots(self.sim, {1: self.a})
        self.scan()
        delete_message(Message.objects.get().pk)
        self.slots(self.sim, {})
        self.slots(self.memory, {5: self.a})
        self.scan()
        self.assertFalse(Message.objects.exists())
        self.assertEqual(Receipt.objects.filter(pdu="", message=None).count(), 2)
        self.memory.delete.assert_called_once_with(5)
        self.assertEqual(self.forward.call_count, 1)

    def test_multipart_can_span_stores_with_a_duplicated_part(self):
        first, second = segment(1, "Hello "), segment(2, "there")
        self.slots(self.sim, {2: second})
        self.slots(self.memory, {0: second, 2: first})
        self.scan()
        message = Message.objects.get()
        self.assertEqual((message.text, message.saved_parts), ("Hello there", 2))
        self.assertEqual(message.receipts.count(), 3)
        self.assertEqual(self.memory.delete.call_count, 2)

    def test_legacy_memory_part_joins_a_later_sim_part(self):
        original = archive(self.source("ME"), 1, segment(1, "Hello "))
        self.slots(self.sim, {1: segment(2, "again")})
        self.scan()
        message = Message.objects.get()
        self.assertEqual((message.pk, message.text), (original.message_id, "Hello again"))
        self.sim.delete.assert_called_once_with(1)

    def test_legacy_memory_part_joins_a_later_memory_part(self):
        original = archive(self.source("ME"), 3, segment(1, "Older "))
        self.slots(self.memory, {0: segment(2, "archive")})
        self.scan()
        message = Message.objects.get()
        self.assertEqual((message.pk, message.text), (original.message_id, "Older archive"))
        self.memory.delete.assert_called_once_with(0)

    def test_ambiguous_multipart_reference_retains_the_slot(self):
        archive(self.source("SM"), 1, segment(1, "First "))
        archive(self.source("ME"), 1, segment(1, "Second "))
        self.slots(self.memory, {2: segment(2, "part")})
        self.scan("warning")
        self.assertEqual(Message.objects.filter(saved_parts=1).count(), 2)
        self.memory.delete.assert_not_called()

    def test_changed_and_invalid_memory_slots_stay_on_device(self):
        self.slots(self.memory, {4: self.a, 5: "00"})
        self.memory.read_pdu.side_effect = lambda slot: self.b
        self.scan("warning")
        self.assertIsNone(Receipt.objects.get().cleared_at)
        self.memory.read_pdu.assert_called_once_with(4)
        self.memory.delete.assert_not_called()
        self.sim.delete.assert_not_called()

    def test_sim_failure_does_not_prevent_memory_import(self):
        self.sim.list_pdus.side_effect = TimeoutError()
        self.slots(self.memory, {3: self.b})
        self.scan("error")
        self.assertEqual(Message.objects.get().text, "Second")
        self.memory.delete.assert_called_once_with(3)
        self.assertIn("SIM", SyncStatus.objects.get().detail)

    def test_duplicate_slots_remain_pending_until_all_copies_are_gone(self):
        self.slots(self.memory, {1: self.a, 2: self.a})
        self.memory.read_pdu.side_effect = [self.a, self.b]
        self.scan("warning")
        self.assertIsNone(Receipt.objects.get().cleared_at)
        self.memory.delete.assert_called_once_with(1)
        self.slots(self.memory, {2: self.a})
        self.scan()
        self.assertIsNotNone(Receipt.objects.get().cleared_at)
        self.assertEqual(self.forward.call_count, 1)

    def test_archive_failure_for_memory_never_authorizes_a_delete(self):
        self.slots(self.memory, {1: self.a})
        with patch("inbox.sync.Receipt.objects.create", side_effect=OperationalError("disk full")):
            self.scan("error")
        self.memory.delete.assert_not_called()
        self.assertFalse(Message.objects.exists())
