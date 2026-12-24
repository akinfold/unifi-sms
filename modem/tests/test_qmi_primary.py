"""Exercise interface selection without opening a real SSH connection."""

import struct
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, call, patch

from modem.balance import BalanceReplyTimeout
from modem.client import ATRejected, ModemClient, ModemDualResponseFailure, ModemError, ModemResponseFailure
from modem.outbound import OutboundUnknown
from modem.qmi import ProtocolError, Rejected, ResponseTimeout, WMS
from modem.recovery import DeviceRecoveryClient
from modem.tests.test_outbound import ICCID, PHONE, SIM
from modem.tests.test_qmi import Proxy, SUCCESS, response


class PrimaryTests(unittest.TestCase):
    def setUp(self):
        self.client = ModemClient("example.invalid", 22, "user", "key", "known_hosts")
        self.wms = Mock(timeout=5, indications=[])
        self.wms.subscriber_number.return_value = PHONE
        self.open = self.enterContext(patch("modem.client.open_wms", return_value=nullcontext(self.wms)))
        self.enterContext(patch.object(self.client, "_connect"))
        self.enterContext(patch.object(self.client, "_open_port"))
        self.client._ssh = Mock()
        self.client._channel = Mock(closed=True)
        self.at = self.enterContext(patch.object(self.client, "_request", side_effect=AssertionError))
        self.enterContext(self.client)

    def test_one_bridge_for_number_identity_network_and_lte_without_serial_commands(self):
        self.wms.request.side_effect = [
            {1: ICCID.encode() + b"F"},
            {1: struct.pack("<HHB", 234, 5, 0), 0x12: b"\1\1"},
            {0x10: b"\0\7Example"},
            {1: b"\1\0\1\2\1\x08"},
            {0x14: struct.pack("<bbhh", -60, -8, -99, 135)},
        ]
        self.assertEqual(self.client.phone_numbers(), [PHONE])
        self.assertEqual(self.client.balance_identity(), (SIM, "234005"))
        self.assertEqual(self.client.balance_carrier_name(), "Example")
        self.assertEqual(self.client.signal_quality(), {"rsrp": -99, "rsrq": -8, "sinr": 13.5})
        self.assertEqual(self.wms.request.call_args_list, [
            call(2, 0x3C), call(3, 0x25), call(3, 0x39), call(3, 0x24), call(3, 0x4F),
        ])
        self.open.assert_called_once_with(
            self.client._ssh, self.client.timeout, self.client.device, messaging=False
        )
        self.wms.ensure_messaging.assert_not_called()
        self.at.assert_not_called()

    def test_detached_lte_does_not_report_stale_measurements_or_query_at(self):
        self.wms.request.return_value = {1: b"\1\0\2\2\1\x08"}
        self.assertEqual(self.client.signal_quality(), {})
        self.at.assert_not_called()

    def test_ambiguous_mnc_uses_at_without_guessing_leading_zeroes(self):
        self.wms.request.return_value = {1: struct.pack("<HHB", 234, 5, 0)}
        self.at.side_effect = [['+CRSM: 144,0,"00000002"'], ["234050000000000"]]
        self.assertEqual(self.client._home_network(), "23405")

    def test_bridge_failure_keeps_at_lock_and_prepares_storage_only_once(self):
        self.open.side_effect = OSError()
        self.at.side_effect = [
            [f'+CNUM: "","{PHONE}",145'], ["+CMGF: 0"], [], [], [], [],
        ]
        self.assertEqual(self.client.phone_numbers(), [PHONE])
        self.assertEqual(self.client.list_pdus(), {})
        self.assertEqual(self.client.list_pdus(), {})
        self.open.assert_called_once()
        self.assertEqual(self.at.call_args_list, [
            call("+CNUM"), call("+CMGF?"), call("+CMGF=0"), call('+CPMS="SM"'),
            call("+CMGL=4"), call("+CMGL=4"),
        ])

    def test_wms_rejection_allows_at_before_any_slot_is_exposed(self):
        self.wms.request.side_effect = Rejected(71)
        self.at.side_effect = [["+CMGF: 0"], [], [], ["+CMGL: 4,1,,2", "0001"]]
        self.assertEqual(self.client.list_pdus(), {4: "0001"})
        self.assertEqual(self.client.phone_numbers(), [PHONE])

    def test_each_storage_uses_its_own_interface_even_with_the_same_slot_number(self):
        pdu = {1: b"\0\6\2\0\0\1"}
        self.wms.request.side_effect = [
            {1: struct.pack("<IIB", 1, 4, 0)}, {1: bytes(4)}, pdu,
            Rejected(71), pdu, pdu, {},
        ]
        self.at.side_effect = [
            ["+CMGF: 0"], [], [], ["+CMGL: 4,1,,2", "0002"], ["+CMGR: 1,,2", "0002"], [],
        ]
        memory = self.client.sms_storage("ME")
        self.assertEqual(self.client.list_pdus(), {4: "0001"})
        self.assertEqual(memory.list_pdus(), {4: "0002"})
        self.assertEqual(self.client.read_pdu(4), "0001")
        self.client.delete(4)
        self.assertEqual(self.wms.request.call_args.args,
                         (5, 0x24, bytes.fromhex("010100001004000400000012010001")))
        self.assertEqual(memory.read_pdu(4), "0002")
        memory.delete(4)
        self.assertEqual(self.at.call_args_list, [
            call("+CMGF?"), call("+CMGF=0"), call('+CPMS="ME"'), call("+CMGL=4"),
            call("+CMGR=4"), call("+CMGD=4"),
        ])

    def test_at_slot_verification_expires_when_selecting_another_store(self):
        self.wms.request.side_effect = Rejected(71)
        self.at.side_effect = [
            ["+CMGF: 0"], [], [], ["+CMGL: 4,1,,2", "0001"], ["+CMGR: 1,,2", "0001"],
            [], ["+CMGL: 4,0,,2", "0002"], ["+CMGR: 1,,2", "0002"], [], [],
        ]
        memory = self.client.sms_storage("ME")
        self.assertEqual(self.client.list_pdus(), {4: "0001"})
        self.assertEqual(self.client.read_pdu(4), "0001")
        self.assertEqual(memory.list_pdus(), {4: "0002"})
        self.assertEqual(memory.read_pdu(4), "0002")
        with self.assertRaises(ModemError):
            self.client.delete(4)
        memory.delete(4)
        self.client._prepare_at_sms("SM")
        with self.assertRaises(ModemError):
            self.client.delete(4)
        self.assertEqual(self.at.call_args_list, [
            call("+CMGF?"), call("+CMGF=0"), call('+CPMS="SM"'), call("+CMGL=4"),
            call("+CMGR=4"), call('+CPMS="ME"'), call("+CMGL=4"), call("+CMGR=4"),
            call("+CMGD=4"), call('+CPMS="SM"'),
        ])

    def test_at_listing_ignores_outgoing_slots_and_checks_received_status_again(self):
        self.wms.request.side_effect = Rejected(71)
        self.at.side_effect = [
            ["+CMGF: 0"], [], [],
            ["+CMGL: 2,2,,2", "0001", "+CMGL: 3,3,,2", "0002", "+CMGL: 4,0,,2", "0003"],
            ["+CMGR: 3,,2", "0003"], ["+CMGR: 1,,2", "+CMGR: 1,,2", "0003"],
        ]
        memory = self.client.sms_storage("ME")
        self.assertEqual(memory.list_pdus(), {4: "0003"})
        for _ in range(2):
            with self.assertRaises(ModemError):
                memory.read_pdu(4)
            with self.assertRaises(ModemError):
                memory.delete(4)
        self.assertNotIn(call("+CMGD=4"), self.at.call_args_list)

    def test_rejected_at_pdu_mode_must_be_set_before_scanning_another_store(self):
        self.wms.request.side_effect = Rejected(71)
        self.at.side_effect = [
            ["+CMGF: 1"], ATRejected("ERROR"), ["+CMGF: 1"], [], [], [],
        ]
        with self.assertRaises(ATRejected):
            self.client.list_pdus()
        self.assertEqual(self.client.sms_storage("ME").list_pdus(), {})
        self.assertEqual(self.at.call_args_list.count(call("+CMGF=0")), 2)
        self.assertNotIn(call('+CPMS="SM"'), self.at.call_args_list)

    def test_closed_proxy_allows_at_but_incomplete_at_listing_cannot_authorize_deletion(self):
        self.wms.request.side_effect = EOFError()
        self.at.side_effect = [["+CMGF: 0"], [], [], ["+CMGL: 4,1,,2"]]
        with self.assertRaisesRegex(ModemError, "Missing PDU"):
            self.client.list_pdus()
        with self.assertRaisesRegex(ModemError, "List messages"):
            self.client.delete(4)
        self.at.assert_called_with("+CMGL=4")

    def test_corrupt_storage_response_does_not_trigger_at_deletion(self):
        self.wms.request.return_value = {1: b"\1\0\0\0"}
        with self.assertRaises(ProtocolError):
            self.client.list_pdus()
        with self.assertRaises(ModemError):
            self.client.delete(0)
        self.at.assert_not_called()

    def test_unknown_delete_is_not_replayed_or_translated_to_an_at_slot(self):
        pdu = {1: b"\0\6\2\0\0\1"}
        self.wms.request.side_effect = [
            {1: struct.pack("<IIB", 1, 0, 0)}, {1: bytes(4)}, pdu, pdu, pdu, ResponseTimeout(),
        ]
        self.assertEqual(self.client.list_pdus(), {0: "0001"})
        self.assertEqual(self.client.read_pdu(0), "0001")
        with self.assertRaises(ResponseTimeout):
            self.client.delete(0)
        with self.assertRaises(ProtocolError):
            self.client.delete(0)
        self.assertEqual(sum(c.args[1] == 0x24 for c in self.wms.request.call_args_list), 1)
        self.at.assert_not_called()

    def test_only_a_sent_dms_request_and_silent_at_count_together(self):
        self.at.side_effect = ModemResponseFailure()
        self.wms.subscriber_number.side_effect = ResponseTimeout()
        with self.assertRaises(ModemDualResponseFailure):
            self.client.phone_numbers()
        self.at.side_effect = ModemResponseFailure(unanswered=False)
        with self.assertRaises(ModemResponseFailure) as result:
            self.client.phone_numbers()
        self.assertNotIsInstance(result.exception, ModemDualResponseFailure)
        self.wms.ensure_client.side_effect = ResponseTimeout()
        self.at.side_effect = ModemResponseFailure()
        with self.assertRaises(ModemResponseFailure) as result:
            self.client.phone_numbers()
        self.assertNotIsInstance(result.exception, ModemDualResponseFailure)

    def test_voice_support_failure_falls_back_before_submission(self):
        self.wms.request.side_effect = [Rejected(71), {1: ICCID.encode()}]
        self.at.side_effect = [[]]
        with patch.object(self.client, "_request_ussd", return_value="10") as submit:
            reply = self.client.request_balance({"transport": "ussd", "code": "*123#"}, expected_sim=SIM)
        self.assertEqual(reply, "10")
        self.at.assert_called_once_with("+CUSD=?")
        submit.assert_called_once()

    def test_ussd_timeout_after_submission_never_uses_at(self):
        self.wms.request.side_effect = [
            {0x10: b"\x08\0" + b"\xff" * 8}, {}, {1: ICCID.encode()}, ResponseTimeout(), {},
        ]
        with self.assertRaises(BalanceReplyTimeout):
            self.client.request_balance({"transport": "ussd", "code": "*123#"}, expected_sim=SIM)
        self.assertEqual([c.args[:2] for c in self.wms.request.call_args_list], [
            (9, 0x1E), (9, 3), (2, 0x3C), (9, 0x3A), (9, 0x3C),
        ])
        self.at.assert_not_called()

    def test_send_uses_qmi_smsc_and_identity_and_never_replays(self):
        self.wms.request.side_effect = [{1: b"145\x06+12345"}, {1: ICCID.encode()}]
        self.wms.send.side_effect = OutboundUnknown()
        with self.assertRaises(OutboundUnknown):
            self.client.send_sms("qmi_ims_off", PHONE, "hello", expected_sim=SIM)
        self.assertEqual(self.wms.request.call_args_list, [call(5, 0x34), call(2, 0x3C)])
        self.wms.send.assert_called_once()
        self.at.assert_not_called()


class StatusTests(unittest.TestCase):
    def test_recovery_probes_dms_without_allocating_wms_or_using_at(self):
        channel = Proxy([
            response(0, 0, 1, 0x22, SUCCESS + "0102000206"),
            response(2, 6, 2, 0x2D, SUCCESS + "01010000"),
        ])
        client = DeviceRecoveryClient("example.invalid", 22, "user", "key", "known_hosts")
        client._ssh = Mock()
        self.addCleanup(client.__exit__, None, None, None)
        with (
            patch("modem.client.open_wms", return_value=nullcontext(WMS(channel, 1))),
            patch.object(client, "boot_identity", return_value="boot"),
            patch.object(client, "_open_port") as serial,
        ):
            self.assertEqual(client.status(), {"healthy": True, "boot_id": "boot"})
        serial.assert_not_called()
        self.assertEqual(len(channel.sent), 2)

    def test_silence_requires_a_started_at_command_and_no_partial_reply(self):
        for parts, silent in [
            ([], False), ([b"__UNIFI_SMS_BEGIN__\n"], True),
            ([b"__UNIFI_SMS_BEGIN__\n+CMG"], False),
            ([b"__UNIFI_SMS_BEGIN__\nAT+CMGF?\r\n"], False),
        ]:
            with self.subTest(parts=parts):
                client = ModemClient("example.invalid", 22, "user", "key", "known_hosts")
                client._channel = Mock()
                client._channel.recv.side_effect = [*parts, TimeoutError()]
                with self.assertRaises(ModemResponseFailure) as failure:
                    client._request("+CMGF?")
                self.assertEqual(failure.exception.unanswered, silent)
