"""The wellbeing stats refresh: one framework for every derived metric.

``refresh(conn, subject, metric, start, end)`` rebuilds the derived rows of one subject:

1. validates the metric and the (inclusive) day range, or computes the subject's full
   history when no range is given (input observations plus existing derived rows, so
   stale rows are removed too);
2. takes the metric's session advisory lock from ``ops.lock_ids``;
3. walks the range in batches. Each batch counts its inputs first; when the count is
   above the metric's soft cap the batch is halved (down to one day, which is always
   processed whatever its size), and after small batches it grows again. So a refresh
   never fails because of volume;
4. per batch, in one committed transaction: reads the inputs (with a margin of days
   around the batch so cross-midnight and offset effects are seen), derives the rows,
   deletes every derived row of the batch's days for that metric **whatever its
   method_version**, and inserts the new rows.

Rows carry ``unit``/``unit_basis`` (``source`` | ``default``), ``flags`` and, where the
table has them, ``utc_offset_minutes``/``offset_assumed`` (common.py). The connection
must be a ``health_stats_writer`` connection; the function commits per batch.

Metric modules (sleep.py, weight.py, blood_pressure.py, heart_rate.py, spo2.py) provide a
``SPEC`` with ``load``, ``derive`` and ``write``. The metric ``activity`` rebuilds the Apple
Health activity series instead (device_sync/activity.py), with the same report.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic
from typing import Callable

import psycopg

from .common import MAX_DAY, METHODS, MIN_DAY, REFRESH_METRICS

DEFAULT_BATCH_DAYS = 31
MAX_BATCH_DAYS = 366


class RefreshError(Exception):
    """Invalid refresh request (unknown metric or subject, bad range)."""


@dataclass
class Derived:
    """What ``derive`` returns: day rows to write and counters for the report."""

    rows: list = field(default_factory=list)
    inputs: int = 0
    excluded: Counter = field(default_factory=Counter)


# Inputs of the metrics that are never packed (weight, blood pressure): preferred, valid
# wellbeing observations whose instant (or, for day-precision rows, collection date) lies in
# the window. Both arms use an index (observations_metric_time / observations_metric_date).
INPUT_FILTER = """o.subject_key = %(subject)s AND o.metric = ANY(%(metrics)s) AND o.evidence_domain = 'wellbeing'
      AND o.is_preferred AND o.quality_status = 'valid'
      AND ((o.start_at >= %(low)s AND o.start_at < %(high)s)
           OR (o.start_at IS NULL AND o.collection_date BETWEEN %(first)s AND %(last)s))"""

INPUT_ROWS = f"""health.observations o
             WHERE {INPUT_FILTER}"""

# The same inputs through wellbeing.samples() (migration 020), for heart rate, SpO2 and sleep:
# their old days will be packed (docs/spec/wellbeing-storage.md).
INPUT_SAMPLES = """wellbeing.samples(%(subject)s, %(metrics)s::text[], %(low)s, %(high)s) o
             WHERE o.is_preferred AND o.quality_status = 'valid'"""


@dataclass(frozen=True)
class MetricSpec:
    name: str
    lock: str  # name in ops.lock_ids
    tables: tuple[str, ...]  # derived tables with (subject_key, day); children cascade
    input_metrics: tuple[str, ...]
    margin_days: int
    batch_cap: int  # soft cap of input rows per batch
    load: Callable  # (conn, subject, window) -> list[dict]
    derive: Callable  # (rows, home_zone, start, end) -> Derived
    write: Callable  # (conn, subject, method, derived) -> int rows written
    row_flags: Callable = lambda row: row.get("flags", [])
    inputs: str = INPUT_ROWS  # FROM and WHERE of the input rows ``o``

    @property
    def method(self) -> str:
        return METHODS[self.name]


@dataclass(frozen=True)
class Window:
    """Batch days (inclusive) and the input window around them."""

    start: date
    end: date
    margin_days: int

    @property
    def first_input_day(self) -> date:
        return max(self.start - timedelta(days=self.margin_days), date(1900, 1, 1))

    @property
    def last_input_day(self) -> date:
        return min(self.end + timedelta(days=self.margin_days), date(9999, 12, 30))

    @property
    def low(self) -> datetime:
        return datetime.combine(self.first_input_day, time.min, timezone.utc)

    @property
    def high(self) -> datetime:
        return datetime.combine(self.last_input_day + timedelta(days=1), time.min, timezone.utc)

    def params(self, subject: str, metrics) -> dict:
        return {"subject": subject, "metrics": list(metrics), "low": self.low, "high": self.high,
                "first": self.first_input_day, "last": self.last_input_day}


def specs() -> dict[str, MetricSpec]:
    from . import blood_pressure, heart_rate, sleep, spo2, weight
    return {spec.name: spec for spec in (sleep.SPEC, weight.SPEC, blood_pressure.SPEC, heart_rate.SPEC, spo2.SPEC)}


def metrics_for(metric: str) -> tuple[str, ...]:
    if metric == "all":
        return REFRESH_METRICS
    if metric not in REFRESH_METRICS:
        raise RefreshError(f"unknown metric {metric!r}; use all or one of {', '.join(REFRESH_METRICS)}")
    return (metric,)


def check_range(start: date | None, end: date | None) -> tuple[date | None, date | None]:
    if (start is None) != (end is None):
        raise RefreshError("give both start and end, or neither (full history)")
    if start is None:
        return None, None
    if start > end:
        raise RefreshError("start must not be after end")
    if start < MIN_DAY or end > MAX_DAY:
        raise RefreshError(f"days must lie between {MIN_DAY} and {MAX_DAY}")
    if (end - start).days > 3660:
        raise RefreshError("a range covers at most 3661 days; omit it for the full history")
    return start, end


def home_zone(conn: psycopg.Connection, subject: str) -> str:
    row = conn.execute("SELECT home_timezone FROM health.subjects WHERE subject_key = %s", (subject,)).fetchone()
    conn.commit()
    if row is None:
        raise RefreshError(f"no such subject {subject!r}")
    return row["home_timezone"]


def history_bounds(conn: psycopg.Connection, subject: str, spec: MetricSpec) -> tuple[date, date] | None:
    """First and last day touched by the metric's inputs or derived rows (min/max per
    metric and column, so each is an index lookup)."""
    found: list[date] = []
    for metric in spec.input_metrics:
        for column in ("start_at", "collection_date"):
            row = conn.execute(
                f"SELECT min({column}) AS low, max({column}) AS high FROM health.observations "
                "WHERE subject_key = %s AND metric = %s", (subject, metric)).fetchone()
            for value in (row["low"], row["high"]):
                if value is not None:
                    found.append(value.date() if isinstance(value, datetime) else value)
    for table in spec.tables:
        row = conn.execute(f"SELECT min(day) AS low, max(day) AS high FROM {table} WHERE subject_key = %s",
                           (subject,)).fetchone()
        found.extend(value for value in (row["low"], row["high"]) if value is not None)
    conn.commit()
    if not found:
        return None
    # Instants are UTC dates; local days can be one day either side.
    low, high = min(found) - timedelta(days=1), max(found) + timedelta(days=1)
    return max(low, MIN_DAY), min(high, MAX_DAY)


def _seconds(value: float) -> str:
    value = int(round(value))
    return f"{value}s" if value < 60 else f"{value // 60}m{value % 60:02d}s"


def _count_inputs(conn, subject: str, spec: MetricSpec, window: Window) -> int:
    row = conn.execute(f"SELECT count(*) AS n FROM {spec.inputs}",
                       window.params(subject, spec.input_metrics)).fetchone()
    return int(row["n"])


def _delete(conn, subject: str, spec: MetricSpec, start: date, end: date) -> int:
    deleted = 0
    for table in spec.tables:
        cur = conn.execute(f"DELETE FROM {table} WHERE subject_key = %s AND day BETWEEN %s AND %s",
                           (subject, start, end))
        deleted += cur.rowcount
    return deleted


def refresh_metric(conn: psycopg.Connection, subject: str, spec: MetricSpec, start: date | None = None,
                   end: date | None = None, progress: Callable[[str], None] | None = None) -> dict:
    """Refresh one metric for one subject; returns the report (counts only)."""
    start, end = check_range(start, end)
    zone = home_zone(conn, subject)
    report = {"method": spec.method, "start": None, "end": None, "batches": 0, "inputs": 0, "rows_written": 0,
              "rows_deleted": 0, "excluded": {}, "flags": {}}
    say = progress or (lambda line: None)
    began = monotonic()
    if not conn.execute("SELECT pg_try_advisory_lock(ops.lock_id(%s)) AS ok", (spec.lock,)).fetchone()["ok"]:
        say(f"{spec.name}: waiting for lock {spec.lock} (another refresh or the job worker holds it)")
        conn.execute("SELECT pg_advisory_lock(ops.lock_id(%s))", (spec.lock,))
        say(f"{spec.name}: lock acquired after {_seconds(monotonic() - began)}")
    conn.commit()
    began = monotonic()
    try:
        if start is None:
            say(f"{spec.name}: finding the history range")
            bounds = history_bounds(conn, subject, spec)
            if bounds is None:
                say(f"{spec.name}: no data")
                return report
            start, end = bounds
        report["start"], report["end"] = start, end
        total_days = (end - start).days + 1
        say(f"{spec.name}: refreshing {start}..{end} ({total_days} days, method {spec.method})")
        excluded, flags = Counter(), Counter()
        batch_days = DEFAULT_BATCH_DAYS
        cursor_day = start
        while cursor_day <= end:
            batch_end = min(cursor_day + timedelta(days=batch_days - 1), end)
            window = Window(cursor_day, batch_end, spec.margin_days)
            with conn.transaction():
                count = _count_inputs(conn, subject, spec, window)
                if count > spec.batch_cap and batch_end > cursor_day:
                    batch_days = max(1, (batch_end - cursor_day).days // 2)
                    say(f"{spec.name}: {cursor_day}..{batch_end} has {count} inputs (cap {spec.batch_cap}); "
                        f"retrying with {batch_days} day(s)")
                    continue  # smaller batch; nothing written in this transaction
                derived = spec.derive(spec.load(conn, subject, window), zone, cursor_day, batch_end)
                report["rows_deleted"] += _delete(conn, subject, spec, cursor_day, batch_end)
                report["rows_written"] += spec.write(conn, subject, spec.method, derived)
            report["batches"] += 1
            report["inputs"] += derived.inputs
            excluded.update(derived.excluded)
            for row in derived.rows:
                flags.update(spec.row_flags(row))
            done_days = (batch_end - start).days + 1
            say(f"{spec.name}: {cursor_day}..{batch_end} done ({100 * done_days // total_days}%), "
                f"inputs {derived.inputs}, rows {len(derived.rows)}, {_seconds(monotonic() - began)} so far")
            if count * 4 < spec.batch_cap:
                batch_days = min(batch_days * 2, MAX_BATCH_DAYS)
            cursor_day = batch_end + timedelta(days=1)
        report["excluded"] = dict(sorted(excluded.items()))
        report["flags"] = dict(sorted(flags.items()))
        say(f"{spec.name}: finished in {_seconds(monotonic() - began)}: {report['batches']} batch(es), "
            f"{report['inputs']} inputs, {report['rows_written']} rows written, {report['rows_deleted']} deleted")
        return report
    finally:
        if not conn.closed:
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
            conn.execute("SELECT pg_advisory_unlock(ops.lock_id(%s))", (spec.lock,))
            conn.commit()


def refresh_one(conn: psycopg.Connection, subject: str, name: str, start: date | None = None,
                end: date | None = None, progress: Callable[[str], None] | None = None) -> dict:
    """Refresh one of REFRESH_METRICS; returns its report."""
    if name == "activity":
        from ..device_sync import activity
        return activity.rebuild(conn, subject, start, end, progress)
    return refresh_metric(conn, subject, specs()[name], start, end, progress)


def refresh(conn: psycopg.Connection, subject: str, metric: str = "all", start: date | None = None,
            end: date | None = None, progress: Callable[[str], None] | None = None) -> dict:
    """Refresh ``metric`` (``all`` or one of REFRESH_METRICS) for ``subject``; ``start``/``end``
    inclusive, or both None for the full history. Returns ``{subject, metric, start, end,
    metrics: {name: report}}``."""
    names = metrics_for(metric)
    start, end = check_range(start, end)
    home_zone(conn, subject)  # fail early for an unknown subject
    reports = {name: refresh_one(conn, subject, name, start, end, progress) for name in names}
    return {"subject": subject, "metric": metric, "start": start, "end": end, "metrics": reports}


# ---- Status ---------------------------------------------------------------------------------

STATUS_TABLES = {
    "sleep": ("wellbeing.sleep_days",),
    "weight": ("wellbeing.weight_days",),
    "blood_pressure": ("wellbeing.bp_measurements",),
    "heart_rate": ("wellbeing.heart_rate_days", "wellbeing.resting_heart_rate_days"),
    "spo2": ("wellbeing.spo2_days",),
}


def status(conn: psycopg.Connection, subject: str) -> dict:
    """Per metric and table: rows, first/last day, methods present, last refresh time."""
    result = {}
    for metric, tables in STATUS_TABLES.items():
        entries = []
        for table in tables:
            row = conn.execute(
                f"SELECT count(*) AS rows, min(day) AS first_day, max(day) AS last_day, "
                f"array_agg(DISTINCT method_version ORDER BY method_version) FILTER (WHERE method_version IS NOT NULL) "
                f"AS methods, max(refreshed_at) AS last_refreshed FROM {table} WHERE subject_key = %s",
                (subject,)).fetchone()
            entries.append({"table": table, "rows": int(row["rows"]), "first_day": row["first_day"],
                            "last_day": row["last_day"], "methods": row["methods"] or [],
                            "last_refreshed": row["last_refreshed"]})
        result[metric] = {"current_method": METHODS[metric], "tables": entries}
    return {"subject": subject, "metrics": result}
