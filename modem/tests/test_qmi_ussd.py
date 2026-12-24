import struct
import unittest
from unittest.mock import Mock

from modem.balance import BalanceReplyTimeout
from modem.outbound import OutboundError, OutboundUnknown
from modem.qmi import ProtocolError, Rejected, _tlv
from modem.qmi_ussd import USSDUnavailable, prepare_ussd, request_ussd


def supported(*messages):
    mask = bytearray(8)
    for message in messages:
        index, bit = divmod(message, 8)
        mask[index] |= 1 << bit
    return {0x10: struct.pack("<H", len(mask)) + mask}


def modem(*responses):
    wms = Mock(timeout=7, indications=[])
    wms.request.side_effect = responses
    return wms


class QMIUSSDTests(unittest.TestCase):
    def test_preparation_checks_support_and_registers_only_ussd_events(self):
        wms = modem(supported(3, 0x3A, 0x3C), {})
        prepare_ussd(wms)
        wms.ensure_client.assert_called_once_with(9)
        self.assertEqual(wms.request.call_args_list, [
            unittest.mock.call(9, 0x1E),
            unittest.mock.call(9, 3, _tlv(0x16, b"\x01")),
        ])

    def test_preparation_failures_are_safe_to_fallback(self):
        for reply in ({}, {0x10: b"\x08\x00\x01"}, supported(0x3A), Rejected(94), TimeoutError()):
            with self.subTest(reply=reply):
                wms = modem(reply)
                with self.assertRaises(USSDUnavailable):
                    prepare_ussd(wms)
                self.assertEqual(wms.request.call_count, 1)
                self.assertEqual(wms.timeout, 7)

    def test_allocation_and_registration_failures_are_safe(self):
        wms = modem()
        wms.ensure_client.side_effect = ProtocolError("allocation")
        with self.assertRaises(USSDUnavailable):
            prepare_ussd(wms)
        wms.request.assert_not_called()
        wms = modem(supported(3, 0x3A, 0x3C), Rejected(94))
        with self.assertRaises(USSDUnavailable):
            prepare_ussd(wms)
        self.assertEqual(wms.request.call_count, 2)

    def test_ascii_response_and_single_submission(self):
        wms = modem({0x12: b"\x01\x06GBP 12"}, {})
        self.assertEqual(request_ussd(wms, "*123#", 30), "GBP 12")
        self.assertEqual(wms.request.call_args_list, [
            unittest.mock.call(9, 0x3A, _tlv(1, b"\x01\x05*123#")),
            unittest.mock.call(9, 0x3C),
        ])
        self.assertEqual(wms.timeout, 7)

    def test_utf16_array_takes_precedence_over_legacy_payload(self):
        text = "Баланс 12 €"
        raw = text.encode("utf-16-le")
        wms = modem({0x16: bytes([len(raw) // 2]) + raw, 0x12: b"invalid"}, {})
        self.assertEqual(request_ussd(wms, "*100#", 30), text)

    def test_ucs2_legacy_response_uses_network_byte_order(self):
        raw = "Баланс".encode("utf-16-be")
        wms = modem({0x12: bytes([3, len(raw)]) + raw}, {})
        self.assertEqual(request_ussd(wms, "*100#", 30), "Баланс")

    def test_invalid_responses_are_rejected_and_cancelled(self):
        for fields in ({0x12: b"\x01"}, {0x12: b"\x02\x01A"},
                       {0x12: b"\x01\x02A"}, {0x12: b"\x01\x01\x00"},
                       {0x16: b"\x01\x00"}, {0x16: b"\x01\x00\xd8"},
                       {0x12: b"\x03\x01A"}):
            with self.subTest(fields=fields):
                wms = modem(fields, {})
                with self.assertRaises(OutboundError):
                    request_ussd(wms, "*100#", 30)
                self.assertEqual(wms.request.call_count, 2)
                self.assertEqual(wms.timeout, 7)

    def test_interactive_indication_is_rejected(self):
        wms = modem({0x12: b"\x01\x04Menu"}, {})
        wms.indications = [(9, 0x3E, {1: b"\x02"})]
        with self.assertRaisesRegex(OutboundError, "interactive"):
            request_ussd(wms, "*100#", 30)
        self.assertEqual(wms.request.call_count, 2)

    def test_completed_indication_can_supply_the_reply(self):
        wms = modem({}, {})
        wms.indications = [(5, 0x3E, {}), (9, 0x3E, {1: b"\x01", 0x10: b"\x01\x02OK"})]
        self.assertEqual(request_ussd(wms, "*100#", 30), "OK")

    def test_sms_acknowledgement_does_not_cancel(self):
        wms = modem({})
        self.assertIsNone(request_ussd(wms, "*100#", 30, sms_reply=True))
        self.assertEqual(wms.request.call_count, 1)
        self.assertEqual(wms.timeout, 7)

    def test_cancelled_start_never_submits(self):
        wms = modem()
        on_start = Mock(return_value=False)
        self.assertIsNone(request_ussd(wms, "*100#", 30, on_start=on_start))
        on_start.assert_called_once_with()
        wms.request.assert_not_called()

    def test_start_callback_error_never_submits(self):
        wms = modem()
        with self.assertRaisesRegex(RuntimeError, "callback"):
            request_ussd(wms, "*100#", 30, on_start=Mock(side_effect=RuntimeError("callback")))
        wms.request.assert_not_called()

    def test_failures_never_replay_and_always_restore_timeout(self):
        for error, expected in ((TimeoutError(), BalanceReplyTimeout),
                                (OSError("write"), OutboundUnknown),
                                (Rejected(71), OutboundError),
                                (Rejected(3), OutboundUnknown),
                                (ProtocolError("frame"), OutboundUnknown)):
            with self.subTest(error=error):
                wms = modem(error, OSError("cancel"))
                with self.assertRaises(expected):
                    request_ussd(wms, "*100#", 30)
                self.assertEqual(wms.request.call_count, 2)
                self.assertEqual(wms.request.call_args_list[1], unittest.mock.call(9, 0x3C))
                self.assertEqual(wms.timeout, 7)

    def test_sms_timeout_is_unknown_and_cancelled(self):
        wms = modem(TimeoutError(), {})
        with self.assertRaises(OutboundUnknown) as caught:
            request_ussd(wms, "*100#", 30, sms_reply=True)
        self.assertNotIsInstance(caught.exception, BalanceReplyTimeout)
        self.assertEqual(wms.request.call_count, 2)

    def test_invalid_code_never_submits(self):
        wms = modem()
        with self.assertRaises(ValueError):
            request_ussd(wms, '*100#"', 30)
        wms.request.assert_not_called()

    def test_interactive_sms_reply_is_cancelled(self):
        wms = modem({}, {})
        wms.indications = [(9, 0x3E, {1: b"\x02"})]
        with self.assertRaisesRegex(OutboundError, "interactive"):
            request_ussd(wms, "*100#", 30, sms_reply=True)
        self.assertEqual(wms.request.call_args_list[-1], unittest.mock.call(9, 0x3C))

    def test_unknown_indication_action_is_rejected(self):
        for action in (None, b"", b"\x03", b"\x01\x00"):
            wms = modem({}, {})
            wms.indications = [(9, 0x3E, {1: action})]
            with self.assertRaises(OutboundError):
                request_ussd(wms, "*100#", 30)

    def test_timeout_applies_to_submit_and_cleanup_is_bounded(self):
        wms = modem()
        seen = []
        def request(*args):
            seen.append(wms.timeout)
            return {}
        wms.request.side_effect = request
        request_ussd(wms, "*100#", 30)
        self.assertEqual(seen, [30, 5])
        self.assertEqual(wms.timeout, 7)
