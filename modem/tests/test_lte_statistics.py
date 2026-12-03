from unittest import TestCase
from unittest.mock import patch

from modem.client import ATRejected, ModemClient
from modem.lte_statistics import TRAFFIC_COMMAND, parse_traffic_counters, parse_signal_quality
from modem.ssh import SSHCommandError


class LteStatisticsTests(TestCase):
    def test_primary_lte_metrics_ignore_the_diversity_chain_and_secondary_cell(self):
        lines = [
            "System mode:   LTE          PS state: Attached",
            "PCC RxM RSSI:  -65\t\tRSRP (dBm): -97",
            "PCC RxD RSSI:  -64\t\tRSRP (dBm): -89",
            "SCC RxM RSSI:  -51\t\tRSRP (dBm): -76",
            "RSRQ (dB): -11",
            "SINR (dB): -1.6",
        ]
        self.assertEqual(parse_signal_quality(lines), {"rsrp": -97, "rsrq": -11, "sinr": -1.6})

    def test_missing_service_and_invalid_fields_return_no_measurement(self):
        self.assertEqual(parse_signal_quality(["System mode: WCDMA PS state: Attached", "SINR (dB): 8"]), {})
        self.assertEqual(parse_signal_quality(["System mode: LTE PS state: Detached", "SINR (dB): 8"]), {})
        self.assertEqual(parse_signal_quality([
            "System mode: LTE PS state: Attached", "RSRP (dBm): 0", "RSRQ (dB): N/A", "SINR (dB): 255",
        ]), {})

    def test_known_mips_counter_width_and_bounds(self):
        boot = b"11111111-2222-3333-4444-555555555555"
        suffix = b"\n" + boot + b"\n6\n4294967295\n0\n"
        source = boot.decode() + ":6"
        self.assertEqual(parse_traffic_counters(b"4.4.153 mips" + suffix), (source + ":32", 4294967295, 0))
        self.assertEqual(parse_traffic_counters(b"6.1.1 aarch64" + suffix), (source + ":64", 4294967295, 0))
        self.assertIsNone(parse_traffic_counters(b"4.4.153 mips" + suffix.replace(b"4294967295", b"4294967296")))
        self.assertIsNone(parse_traffic_counters(b"6.1.1 aarch64" + suffix.replace(b"4294967295", b"9223372036854775808")))
        self.assertIsNone(parse_traffic_counters(b"unexpected output"))

    def test_unavailable_telemetry_remains_optional(self):
        client = ModemClient("example.test", 22, "test", "key", "known_hosts")
        client._ssh = object()
        with patch("modem.client.read_command", side_effect=SSHCommandError) as read:
            self.assertIsNone(client.traffic_counters())
            read.assert_called_once_with(client._ssh, TRAFFIC_COMMAND, timeout=5)
        with patch.object(client, "_request", side_effect=ATRejected) as request:
            self.assertEqual(client.signal_quality(), {})
            request.assert_called_once_with("!GSTATUS?")
