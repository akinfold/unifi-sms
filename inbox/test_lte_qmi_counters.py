"""Keep WDS deltas separate from kernel counters and missing data calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from django.test import TestCase

from .lte_statistics import history_payload, sample_if_due
from .models import LteSample, LteSamplingState


NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
SOURCE = "qmi-wds:/dev/cdc-wdm0:64"


class QmiCounterSamplingTests(TestCase):
    def setUp(self):
        self.modem = Mock()
        self.modem.signal_quality.return_value = {}

    def sample(self, minute, value):
        self.modem.traffic_counters.return_value = value
        sample_if_due(self.modem, "a" * 64, now=NOW + timedelta(minutes=minute))

    def test_switching_between_qmi_and_kernel_sources_rebases_in_both_directions(self):
        self.sample(0, (SOURCE, 100, 200))
        self.sample(1, (SOURCE, 150, 210))
        self.sample(2, ("boot-a:6:32", 10000, 20000))
        self.sample(3, ("boot-a:6:32", 10100, 20200))
        self.sample(4, (SOURCE, 30000, 40000))
        self.sample(5, (SOURCE, 30030, 40040))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 180, "tx_bytes": 250, "coverage_seconds": 180,
        })
        self.assertEqual(LteSample.objects.count(), 3)

    def test_missing_qmi_sample_invalidates_the_baseline_even_if_counters_recover_higher(self):
        self.sample(0, (SOURCE, 100, 200))
        self.sample(1, None)
        self.assertIsNone(LteSamplingState.objects.get().counters_at)
        self.sample(2, (SOURCE, 10000, 20000))
        self.assertFalse(LteSample.objects.exists())
        self.sample(3, (SOURCE, 10040, 20060))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 40, "tx_bytes": 60, "coverage_seconds": 60,
        })

    def test_decrease_in_either_qmi_counter_rebases_the_whole_pair(self):
        self.sample(0, (SOURCE, 100, 200))
        self.sample(1, (SOURCE, 10000, 10))
        self.sample(2, (SOURCE, 10050, 20))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 50, "tx_bytes": 10, "coverage_seconds": 60,
        })

    def test_invalid_qmi_sample_also_breaks_continuity(self):
        self.sample(0, (SOURCE, 100, 200))
        self.sample(1, (SOURCE, -1, 300))
        self.sample(2, (SOURCE, 10000, 20000))
        self.assertFalse(LteSample.objects.exists())

    def test_zero_qmi_counters_are_valid_and_fingerprints_fit_the_existing_column(self):
        self.sample(0, (SOURCE, 0, 0))
        state = LteSamplingState.objects.get()
        self.assertTrue(state.counter_source.startswith("qmi:"))
        self.assertEqual(len(state.counter_source), 64)
        self.sample(1, (SOURCE, 0, 0))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 0, "tx_bytes": 0, "coverage_seconds": 60,
        })

    def test_long_qmi_gap_rebases_without_claiming_session_continuity(self):
        self.sample(0, (SOURCE, 100, 200))
        self.sample(5, (SOURCE, 150, 210))
        self.sample(11, (SOURCE, 10000, 20000))
        self.sample(12, (SOURCE, 10040, 20060))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 90, "tx_bytes": 70, "coverage_seconds": 360,
        })
        self.assertEqual(LteSample.objects.count(), 2)
