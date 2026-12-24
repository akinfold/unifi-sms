import hashlib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from math import ceil, isfinite

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .audit import event
from .models import LteDailyTraffic, LteSample, LteSamplingState


SAMPLE_INTERVAL = timedelta(minutes=1)
MAX_RATE_INTERVAL = timedelta(minutes=5)
MAX_32_BIT_INTERVAL = timedelta(seconds=90)
MAX_32_BIT_RX_BPS = 330_000_000
MAX_32_BIT_TX_BPS = 60_000_000
SAMPLE_RETENTION = timedelta(days=30)
HISTORY_YEARS = 10
PERIODS = {"24h": (1, 3_600), "7d": (7, 21_600), "30d": (30, 86_400)}
SIGNALS = ("rsrp", "rsrq", "sinr")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND = timedelta(microseconds=1)
DAY = timedelta(days=1)
MICROSECONDS_PER_SECOND = 1_000_000


def _utc_now(now=None):
    return (now or timezone.now()).astimezone(UTC)


def _history_start(today):
    year = today.year - HISTORY_YEARS
    try:
        return today.replace(year=year)
    except ValueError:
        return today.replace(year=year, day=28)


def _read_counters(client):
    try:
        counters = client.traffic_counters()
    except Exception as exc:
        event("error", "statistics.counters_failed", exception=exc)
        return None
    if not isinstance(counters, tuple) or len(counters) != 3:
        return None
    source, rx, tx = counters
    if not isinstance(source, str) or not source:
        return None
    width = 32 if source.endswith(":32") else 64
    if not all(type(value) is int and 0 <= value < 2**width for value in (rx, tx)):
        return None
    fingerprint = hashlib.sha256(source.encode()).hexdigest()
    if source.startswith("qmi-wds:"):
        fingerprint = "qmi:" + fingerprint[:60]
    return fingerprint, width, rx, tx


def _read_signals(client):
    try:
        signals = client.signal_quality()
    except Exception as exc:
        event("error", "statistics.signals_failed", exception=exc)
        return {}
    if not isinstance(signals, dict):
        return {}
    return {
        key: signals[key]
        for key in SIGNALS
        if type(signals.get(key)) in (int, float) and isfinite(signals[key])
    }


def _traffic_slice(start, end, rx, tx, clip_start, clip_end):
    total = (end - start) // MICROSECOND
    left = (max(start, clip_start) - start) // MICROSECOND
    right = (min(end, clip_end) - start) // MICROSECOND
    # Subtract cumulative shares so adjacent slices preserve the original byte totals.
    return (
        rx * right // total - rx * left // total,
        tx * right // total - tx * left // total,
        right - left,
    )


def _record_daily(start, end, rx, tx):
    # A long interval crossing midnight has no reliable split between dates.
    if start.date() != (end - MICROSECOND).date() and end - start > MAX_RATE_INTERVAL:
        return
    day = datetime.combine(start.date(), time.min, tzinfo=UTC)
    while day < end:
        next_day = day + DAY
        received, sent, covered = _traffic_slice(start, end, rx, tx, day, next_day)
        traffic, _ = LteDailyTraffic.objects.get_or_create(date=day.date())
        LteDailyTraffic.objects.filter(pk=traffic.pk).update(
            rx_bytes=F("rx_bytes") + received,
            tx_bytes=F("tx_bytes") + sent,
            covered_microseconds=F("covered_microseconds") + covered,
        )
        day = next_day


def _counter_deltas(state, rx, tx, width, elapsed):
    rx_delta, tx_delta = rx - int(state.rx_counter), tx - int(state.tx_counter)
    if width == 32:
        if elapsed > MAX_32_BIT_INTERVAL:
            return None
        # The link can transfer less than one full 32-bit counter within 90 seconds.
        rx_delta, tx_delta = rx_delta % 2**32, tx_delta % 2**32
        seconds = elapsed.total_seconds()
        if rx_delta * 8 > MAX_32_BIT_RX_BPS * seconds or tx_delta * 8 > MAX_32_BIT_TX_BPS * seconds:
            return None
    elif not (0 <= rx_delta < 2**63 and 0 <= tx_delta < 2**63):
        return None
    return rx_delta, tx_delta


def _update_counters(state, observed_at, counters):
    source, width, rx, tx = counters
    start = state.counters_at
    if start is not None and observed_at <= start:
        return {}
    pair = {}
    if start is not None and state.counter_source == source:
        elapsed = observed_at - start
        # These WDS reads supply no call identifier. A long gap may hide a replacement call.
        continuous = not source.startswith("qmi:") or elapsed <= MAX_RATE_INTERVAL
        deltas = _counter_deltas(state, rx, tx, width, elapsed) if continuous else None
        if deltas is not None:
            rx_delta, tx_delta = deltas
            _record_daily(start, observed_at, rx_delta, tx_delta)
            if elapsed <= MAX_RATE_INTERVAL:
                pair = {"traffic_started_at": start, "rx_bytes": rx_delta, "tx_bytes": tx_delta}
    state.counters_at = observed_at
    state.counter_source = source
    state.rx_counter, state.tx_counter = str(rx), str(tx)
    return pair


def sample_if_due(client, connection_id, *, now=None):
    """Collect at most once per minute under the importer's existing lock."""
    if not connection_id:
        return
    attempted_at = _utc_now(now)
    state = LteSamplingState.objects.filter(pk=1).first() or LteSamplingState()
    if state.connection_id != connection_id:
        state.connection_id = connection_id
        state.counters_at = None
    elif state.attempted_at and attempted_at < state.attempted_at + SAMPLE_INTERVAL:
        return

    counters = _read_counters(client)
    observed_at = _utc_now(now)
    signals = _read_signals(client)
    state.attempted_at = attempted_at
    with transaction.atomic():
        traffic = _update_counters(state, observed_at, counters) if counters is not None else {}
        if counters is None and state.counter_source.startswith("qmi:"):
            # A missing WDS reading may hide a data-call reset. Rebase on recovery.
            state.counters_at = None
        if signals or traffic:
            LteSample.objects.create(observed_at=observed_at, **signals, **traffic)
        state.save()
        LteSample.objects.filter(observed_at__lt=observed_at - SAMPLE_RETENTION).delete()
        LteDailyTraffic.objects.filter(date__lt=_history_start(observed_at.date())).delete()


@dataclass
class _Bucket:
    start: datetime
    end: datetime
    rx_bytes: int = 0
    tx_bytes: int = 0
    covered_microseconds: int = 0
    signals: dict = field(default_factory=dict)

    def add_traffic(self, observation):
        rx, tx, covered = _traffic_slice(
            observation.traffic_started_at, observation.observed_at,
            observation.rx_bytes, observation.tx_bytes, self.start, self.end,
        )
        self.rx_bytes += rx
        self.tx_bytes += tx
        self.covered_microseconds += covered

    def add_signals(self, signals):
        for name, value in signals.items():
            self.signals.setdefault(name, []).append(value)

    def point(self):
        seconds = self.covered_microseconds / MICROSECONDS_PER_SECOND
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "coverage_seconds": seconds,
            "rx_bytes": self.rx_bytes if seconds else None,
            "tx_bytes": self.tx_bytes if seconds else None,
            "rx_bps": self.rx_bytes * 8 / seconds if seconds else None,
            "tx_bps": self.tx_bytes * 8 / seconds if seconds else None,
            **{
                name: sum(self.signals[name]) / len(self.signals[name]) if name in self.signals else None
                for name in SIGNALS
            },
        }


def recent_payload(period, *, now=None):
    if period not in PERIODS:
        raise ValueError("Select a statistics period of 24h, 7d, or 30d.")
    now = _utc_now(now)
    days, bucket_seconds = PERIODS[period]
    window_start = now - timedelta(days=days)
    width = timedelta(seconds=bucket_seconds)
    grid_start = EPOCH + ((window_start - EPOCH) // width) * width
    buckets = [
        _Bucket(max(window_start, grid_start + index * width), min(now, grid_start + (index + 1) * width))
        for index in range(ceil((now - grid_start) / width))
    ]
    latest = {"signal": None, "transfer": None}
    observations = LteSample.objects.filter(observed_at__range=(window_start, now)).order_by("observed_at", "pk")
    for observation in observations.iterator():
        observed_at = observation.observed_at
        index = min((observed_at - grid_start) // width, len(buckets) - 1)
        signals = {name: getattr(observation, name) for name in SIGNALS}
        available = {name: value for name, value in signals.items() if value is not None}
        if available:
            buckets[index].add_signals(available)
            latest["signal"] = {"observed_at": observed_at.isoformat(), **signals}
        if observation.traffic_started_at is not None:
            first = (max(window_start, observation.traffic_started_at) - grid_start) // width
            for bucket in buckets[first:index + 1]:
                bucket.add_traffic(observation)
            seconds = (observed_at - observation.traffic_started_at).total_seconds()
            latest["transfer"] = {
                "observed_at": observed_at.isoformat(),
                "coverage_seconds": seconds,
                "rx_bps": observation.rx_bytes * 8 / seconds,
                "tx_bps": observation.tx_bytes * 8 / seconds,
            }
    return {
        "period": period, "bucket_seconds": bucket_seconds,
        "points": [bucket.point() for bucket in buckets], "latest": latest,
    }


def _parse_day(value):
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("Enter dates in YYYY-MM-DD format.") from None
    if value != day.isoformat():
        raise ValueError("Enter dates in YYYY-MM-DD format.")
    return day


def history_payload(start=None, end=None, group="day", *, now=None):
    if group not in ("day", "month"):
        raise ValueError("Group traffic by day or month.")
    today = _utc_now(now).date()
    earliest = _history_start(today)
    last = _parse_day(end) if end is not None else today
    if not earliest <= last <= today:
        raise ValueError("Select dates within the available range.")
    first = _parse_day(start) if start is not None else max(earliest, last - 29 * DAY)
    if not earliest <= first <= today:
        raise ValueError("Select dates within the available range.")
    if first > last:
        raise ValueError("The From date must be on or before the To date.")

    rows = {}
    totals = {"rx_bytes": None, "tx_bytes": None, "coverage_seconds": 0}
    days = LteDailyTraffic.objects.filter(date__range=(first, last)).order_by("date")
    for traffic in days.iterator():
        label = traffic.date.isoformat()[:7] if group == "month" else traffic.date.isoformat()
        row = rows.setdefault(label, {"date": label, "rx_bytes": 0, "tx_bytes": 0, "coverage_seconds": 0})
        row["rx_bytes"] += traffic.rx_bytes
        row["tx_bytes"] += traffic.tx_bytes
        row["coverage_seconds"] += traffic.covered_microseconds / MICROSECONDS_PER_SECOND
        totals["rx_bytes"] = (totals["rx_bytes"] or 0) + traffic.rx_bytes
        totals["tx_bytes"] = (totals["tx_bytes"] or 0) + traffic.tx_bytes
        totals["coverage_seconds"] += traffic.covered_microseconds / MICROSECONDS_PER_SECOND
    return {
        "min_date": earliest.isoformat(), "max_date": today.isoformat(),
        "from": first.isoformat(), "to": last.isoformat(), "group": group,
        "rows": list(rows.values()), "totals": totals,
    }
