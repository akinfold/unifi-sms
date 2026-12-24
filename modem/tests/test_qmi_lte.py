"""Check read-only LTE requests and counter source selection."""

import struct
from unittest import TestCase
from unittest.mock import Mock, call, patch

from modem import qmi_info
from modem.client import ModemClient
from modem.lte_statistics import TRAFFIC_COMMAND
from modem.qmi import ProtocolError, Rejected, WMS, _tlv
from modem.ssh import SSHCommandError
from modem.tests.test_qmi import Proxy, SUCCESS, response


SOURCE = "qmi-wds:/dev/cdc-wdm0:64"
CONNECTED = {1: b"\2"}
MASK = _tlv(1, struct.pack("<I", 0xC0))


def counters(rx, tx):
    return {0x1A: struct.pack("<Q", rx), 0x19: struct.pack("<Q", tx)}


class QmiLteTests(TestCase):
    def test_wds_requests_only_current_call_byte_counters(self):
        wms = Mock()
        wms.request.side_effect = [CONNECTED, counters(2**63 + 17, 0), CONNECTED]
        self.assertEqual(qmi_info.traffic_counters(wms), (SOURCE, 2**63 + 17, 0))
        wms.ensure_client.assert_called_once_with(1)
        self.assertEqual(wms.request.call_args_list, [
            call(1, 0x22), call(1, 0x24, MASK), call(1, 0x22),
        ])
        wms.ensure_messaging.assert_not_called()

    def test_wds_frames_allocate_and_release_only_the_wds_client(self):
        fields = _tlv(0x19, struct.pack("<Q", 234)) + _tlv(0x1A, struct.pack("<Q", 567))
        channel = Proxy([
            response(0, 0, 1, 0x22, SUCCESS + "0102000107"),
            response(1, 7, 2, 0x22, SUCCESS + "01010002"),
            response(1, 7, 3, 0x24, SUCCESS + fields.hex()),
            response(1, 7, 4, 0x22, SUCCESS + "01010002"),
            response(0, 0, 5, 0x23, SUCCESS),
        ])
        wms = WMS(channel, 1)
        self.assertEqual(qmi_info.traffic_counters(wms), (SOURCE, 567, 234))
        wms.close()
        self.assertEqual(channel.sent, [
            "010f0000000000012200040001010001",
            "010c0000010700020022000000",
            "01130000010700030024000700010400c0000000",
            "010c0000010700040022000000",
            "0110000000000005230005000102000107",
        ])

    def test_disconnected_suspended_and_reconnecting_calls_have_no_wds_measurement(self):
        for status in (1, 3, 4):
            with self.subTest(status=status):
                wms = Mock()
                wms.request.return_value = {1: bytes([status])}
                self.assertIsNone(qmi_info.traffic_counters(wms))
                wms.request.assert_called_once_with(1, 0x22)
        wms = Mock()
        wms.request.side_effect = [CONNECTED, counters(500, 300), {1: b"\1"}]
        self.assertIsNone(qmi_info.traffic_counters(wms))

    def test_malformed_missing_last_call_and_sentinel_counters_are_rejected(self):
        cases = [
            {}, {0x19: bytes(8)}, {0x1A: bytes(8)},
            {0x19: bytes(7), 0x1A: bytes(8)},
            {0x19: bytes(8), 0x1A: bytes(9)},
            {0x1B: bytes(8), 0x1C: bytes(8)},
            counters(2**64 - 1, 0), counters(0, 2**64 - 1),
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                wms = Mock()
                wms.request.side_effect = [CONNECTED, fields]
                with self.assertRaises(ProtocolError):
                    qmi_info.traffic_counters(wms)
        for status in (b"", b"\0", b"\5", b"\2\0"):
            with self.subTest(status=status):
                wms = Mock()
                wms.request.return_value = {1: status}
                with self.assertRaises(ProtocolError):
                    qmi_info.traffic_counters(wms)

    def test_nas_scales_snr_and_ignores_out_of_range_sentinels(self):
        wms = Mock()
        serving = {1: b"\1\0\1\2\1\x08"}
        wms.request.side_effect = [serving, {0x14: struct.pack("<bbhh", -60, -8, -99, 135)}]
        self.assertEqual(qmi_info.signal_quality(wms), {"rsrp": -99, "rsrq": -8, "sinr": 13.5})
        wms.request.side_effect = [serving, {0x14: struct.pack("<bbhh", -128, -128, -32768, 32767)}]
        self.assertEqual(qmi_info.signal_quality(wms), {})
        wms.request.side_effect = [serving, {0x14: struct.pack("<bbhh", -60, -128, -99, 0)}]
        self.assertEqual(qmi_info.signal_quality(wms), {"rsrp": -99, "sinr": 0})


class LteSourceTests(TestCase):
    def setUp(self):
        self.client = ModemClient("example.invalid", 22, "test", "key", "known_hosts")
        self.client._ssh = Mock()
        self.wms = Mock()
        self.enterContext(patch.object(self.client, "_qmi", return_value=self.wms))

    def test_qmi_success_does_not_read_kernel_counters_or_use_at(self):
        self.wms.request.side_effect = [CONNECTED, counters(400, 200), CONNECTED]
        with patch("modem.client.read_command") as read, patch.object(self.client, "_request") as at:
            self.assertEqual(self.client.traffic_counters(), (SOURCE, 400, 200))
        read.assert_not_called()
        at.assert_not_called()

    def test_optional_wds_failures_use_validated_read_only_kernel_counters(self):
        boot = "11111111-2222-3333-4444-555555555555"
        raw = f"4.4.153 mips\n{boot}\n6\n500\n300\n".encode()
        for error in (Rejected(71), ProtocolError(), TimeoutError(), OSError()):
            with self.subTest(error=type(error).__name__):
                self.wms.request.side_effect = error
                with patch("modem.client.read_command", return_value=raw) as read:
                    self.assertEqual(self.client.traffic_counters(), (boot + ":6:32", 500, 300))
                read.assert_called_once_with(self.client._ssh, TRAFFIC_COMMAND, timeout=5)

    def test_disconnected_wds_can_use_kernel_counters_and_unavailable_sources_stay_missing(self):
        self.wms.request.return_value = {1: b"\1"}
        with patch("modem.client.read_command", side_effect=SSHCommandError):
            self.assertIsNone(self.client.traffic_counters())
        with patch("modem.client.read_command", return_value=b"unexpected"):
            self.assertIsNone(self.client.traffic_counters())

    def test_unsupported_nas_uses_the_existing_at_signal_fallback(self):
        self.wms.request.side_effect = Rejected(71)
        lines = ["System mode: LTE PS state: Attached", "RSRP (dBm): -99", "SINR (dB): 0"]
        with patch.object(self.client, "_request", return_value=lines) as at:
            self.assertEqual(self.client.signal_quality(), {"rsrp": -99, "sinr": 0})
        at.assert_called_once_with("!GSTATUS?")
