from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.db import OperationalError
from django.test import TestCase, override_settings

from .lte_statistics import history_payload, recent_payload, sample_if_due
from .models import Installation, LteDailyTraffic, LteSample, LteSamplingState, SyncStatus
from .sync import sync_once
from .test_helpers import seed_connection


NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
MODEM = "a" * 64


class LteStatisticsTests(TestCase):
    def setUp(self):
        self.modem = MagicMock()
        self.modem.signal_quality.return_value = {}

    def sample(self, minutes, counters, signals=None, *, identity=MODEM):
        self.modem.traffic_counters.return_value = counters
        self.modem.signal_quality.return_value = signals or {}
        sample_if_due(self.modem, identity, now=NOW + timedelta(minutes=minutes))

    def test_collection_is_throttled_and_stores_zero_separately_from_missing(self):
        self.sample(0, ("boot-a:64", 400, 200), {"rsrp": -100})
        self.sample(0.5, ("boot-a:64", 400, 200), {"rsrp": -60})
        self.sample(1, ("boot-a:64", 400, 200), {"rsrp": -80, "sinr": 0})

        self.assertEqual(self.modem.traffic_counters.call_count, 2)
        self.assertEqual(self.modem.signal_quality.call_count, 2)
        payload = recent_payload("24h", now=NOW + timedelta(minutes=2))
        self.assertIsNone(payload["points"][-2]["rx_bytes"])
        point = payload["points"][-1]
        self.assertEqual((point["rx_bytes"], point["tx_bps"], point["coverage_seconds"]), (0, 0, 60))
        self.assertEqual((point["rsrp"], point["rsrq"], point["sinr"]), (-90, None, 0))
        self.assertEqual(payload["latest"]["signal"]["rsrp"], -80)
        self.assertEqual(payload["latest"]["transfer"]["rx_bps"], 0)
        self.assertEqual(history_payload(now=NOW)["totals"], {"rx_bytes": 0, "tx_bytes": 0, "coverage_seconds": 60})

    def test_tolerates_independent_missing_or_invalid_readings(self):
        self.sample(0, ("boot-a:64", 100, 200))
        self.modem.traffic_counters.side_effect = TimeoutError
        self.sample(1, None, {"rsrp": -105, "rsrq": float("nan"), "sinr": False})
        self.modem.traffic_counters.side_effect = None
        self.modem.signal_quality.side_effect = TimeoutError
        self.sample(2, ("boot-a:64", 1600, 500))

        payload = recent_payload("24h", now=NOW + timedelta(minutes=3))
        self.assertEqual(payload["points"][-1]["rx_bytes"], 1500)
        self.assertEqual(payload["points"][-1]["rx_bps"], 100)
        self.assertEqual(payload["points"][-1]["coverage_seconds"], 120)
        self.assertEqual(payload["latest"]["signal"], {
            "observed_at": (NOW + timedelta(minutes=1)).isoformat(),
            "rsrp": -105.0, "rsrq": None, "sinr": None,
        })

    def test_counter_rollback_source_and_connection_changes_rebase(self):
        self.sample(0, ("boot-a:64", 100, 100))
        self.sample(1, ("boot-a:64", 10, 800))
        self.sample(2, ("boot-b:64", 50, 900))
        self.sample(3, ("boot-b:64", 100, 1100))
        self.sample(4, ("boot-b:64", 11000, 11000), identity="b" * 64)
        self.sample(5, ("boot-b:64", 11001, 11003), identity="b" * 64)

        history = history_payload(now=NOW)["totals"]
        self.assertEqual(history, {"rx_bytes": 51, "tx_bytes": 203, "coverage_seconds": 120})
        self.assertEqual(LteSample.objects.count(), 2)

    def test_absolute_64_bit_counters_can_exceed_sqlite_integer_range(self):
        self.sample(0, ("boot-a:64", 2**64 - 100, 2**64 - 100))
        self.sample(1, ("boot-a:64", 2**64 - 1, 2**64 - 50))
        self.assertEqual(history_payload(now=NOW)["totals"]["rx_bytes"], 99)
        self.assertEqual(history_payload(now=NOW)["totals"]["tx_bytes"], 50)

    def test_32_bit_wrap_requires_plausible_deltas_and_a_short_same_source_interval(self):
        self.sample(0, ("boot-a:32", 2**32 - 200, 2**32 - 120))
        self.sample(1, ("boot-a:32", 100, 30))
        self.sample(2, ("boot-a:32", 10, 20))
        self.sample(4, ("boot-a:32", 100, 110))
        self.sample(5, ("boot-a:32", 250, 140))
        self.sample(6, ("boot-a:32", 251, 900_000_000))
        self.sample(7, ("boot-b:32", 451, 900_000_200))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 450, "tx_bytes": 180, "coverage_seconds": 120,
        })
        self.assertEqual(LteSample.objects.count(), 2)

    def test_long_64_bit_gap_within_a_day_has_volume_without_rate(self):
        self.sample(0, ("boot-a:64", 100, 100))
        self.sample(30, ("boot-a:64", 400, 500))
        self.assertEqual(history_payload(now=NOW)["totals"], {
            "rx_bytes": 300, "tx_bytes": 400, "coverage_seconds": 1800,
        })
        self.assertIsNone(recent_payload("24h", now=NOW + timedelta(minutes=30))["latest"]["transfer"])

    def test_short_midnight_split_preserves_bytes_and_long_cross_day_gap_is_omitted(self):
        self.sample(719, ("boot-a:64", 100, 200))
        self.sample(721, ("boot-a:64", 107, 203))
        self.sample(2161, ("boot-a:64", 9000, 9000))

        now = NOW + timedelta(days=2)
        timeline = recent_payload("24h", now=NOW + timedelta(minutes=725))["points"]
        self.assertEqual([(point["rx_bytes"], point["tx_bytes"]) for point in timeline[-2:]], [(3, 1), (4, 2)])
        rows = history_payload("2026-12-03", "2026-12-05", now=now)["rows"]
        self.assertEqual(rows, [
            {"date": "2026-12-03", "rx_bytes": 3, "tx_bytes": 1, "coverage_seconds": 60},
            {"date": "2026-12-04", "rx_bytes": 4, "tx_bytes": 2, "coverage_seconds": 60},
        ])

    def test_failed_write_rolls_back_both_daily_totals_and_baseline(self):
        self.sample(0, ("boot-a:64", 100, 100))
        with patch.object(LteSample.objects, "create", side_effect=OperationalError("unavailable")):
            with self.assertRaises(OperationalError):
                self.sample(1, ("boot-a:64", 200, 300))
        self.assertFalse(LteDailyTraffic.objects.exists())
        self.assertEqual(LteSamplingState.objects.get().counters_at, NOW)
        self.sample(1, ("boot-a:64", 200, 300))
        self.assertEqual(history_payload(now=NOW)["totals"]["tx_bytes"], 200)

    def test_retains_daily_volume_separately_from_recent_samples(self):
        expired = NOW - timedelta(days=30, seconds=1)
        retained = NOW - timedelta(days=30)
        LteSample.objects.bulk_create([
            LteSample(observed_at=expired, rsrp=-92), LteSample(observed_at=retained, rsrp=-91),
        ])
        LteDailyTraffic.objects.bulk_create([
            LteDailyTraffic(date=date(2016, 12, 2)),
            LteDailyTraffic(date=date(2016, 12, 3), rx_bytes=17),
        ])
        self.sample(0, None)

        self.assertEqual(list(LteSample.objects.values_list("observed_at", flat=True)), [retained])
        self.assertEqual(list(LteDailyTraffic.objects.values_list("date", flat=True)), [date(2016, 12, 3)])
        leap_day = datetime(2024, 2, 29, tzinfo=UTC)
        self.assertEqual(history_payload(now=leap_day)["min_date"], "2014-02-28")

    def test_history_includes_both_dates_and_month_subtotals_are_filtered(self):
        for day, rx in ((date(2026, 11, 29), 100), (date(2026, 11, 30), 10), (date(2026, 12, 1), 20)):
            LteDailyTraffic.objects.create(date=day, rx_bytes=rx, tx_bytes=1, covered_microseconds=1_000_000)
        result = history_payload("2026-11-30", "2026-12-01", "month", now=NOW)
        self.assertEqual(result["rows"], [
            {"date": "2026-11", "rx_bytes": 10, "tx_bytes": 1, "coverage_seconds": 1},
            {"date": "2026-12", "rx_bytes": 20, "tx_bytes": 1, "coverage_seconds": 1},
        ])
        self.assertEqual(result["totals"], {"rx_bytes": 30, "tx_bytes": 2, "coverage_seconds": 2})
        self.assertEqual(history_payload(now=NOW)["from"], "2026-11-04")
        self.assertIsNone(history_payload("2026-12-02", "2026-12-02", now=NOW)["totals"]["rx_bytes"])

    def test_queries_reject_invalid_filters_and_bound_recent_payloads(self):
        for arguments in (
            ("20261201",), ("2016-12-02",), (None, "2026-12-04"),
            ("2026-12-02", "2026-12-01"), (None, None, "year"), (None, "0001-01-01"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                history_payload(*arguments, now=NOW)
        with self.assertRaises(ValueError):
            recent_payload("year", now=NOW)
        boundary = NOW.replace(hour=0)
        for period, size, seconds in (("24h", 24, 3600), ("7d", 28, 21600), ("30d", 30, 86400)):
            with self.subTest(period=period):
                result = recent_payload(period, now=boundary)
                self.assertEqual(result["bucket_seconds"], seconds)
                points = result["points"]
                self.assertEqual(len(points), size)
                self.assertIsNone(points[-1]["rx_bps"])


class LteStatisticsImportTests(TestCase):
    def test_statistics_reuse_import_connection_and_fail_independently_of_sms(self):
        with TemporaryDirectory() as root, override_settings(DATA_DIR=Path(root)):
            seed_connection()
            Installation.objects.create(completed=True)
            modem = MagicMock()
            modem.__enter__.return_value = modem
            modem.list_pdus.side_effect = [OSError, {}]
            modem.traffic_counters.side_effect = OSError
            modem.signal_quality.return_value = {"rsrp": -98}
            factory = MagicMock(return_value=modem)

            sync_once(factory)
            self.assertEqual(SyncStatus.objects.get().state, "error")
            self.assertEqual(LteSample.objects.get().rsrp, -98)
            modem.signal_quality.side_effect = OSError
            attempted_at = LteSamplingState.objects.get().attempted_at
            LteSamplingState.objects.update(attempted_at=attempted_at - timedelta(minutes=2))
            sync_once(factory)

        self.assertEqual(SyncStatus.objects.get().state, "ok")
        self.assertEqual(modem.traffic_counters.call_count, 2)
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(LteSample.objects.count(), 1)
