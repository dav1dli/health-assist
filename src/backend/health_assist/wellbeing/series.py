"""Shared read machinery for wellbeing series: ranges, buckets, sources and the auto source.

Ranges are ``start`` (inclusive) to ``end`` (exclusive) UTC calendar dates, 1..3661 days
and at most 400 buckets (legacy limits). Resolutions: ``day``, ``week`` (ISO, Monday) and
``month``.

**Sources.** Every derived row belongs to one series (``source_key``). A series response
lists the subject's sources of the metric (``source_key``, device/source codes,
``first_day``/``last_day`` over the whole history and ``rows`` = rows in the requested
range; at most 100) and answers for:

* an explicit ``source`` (64-hex key): that series only;
* ``source=auto``, or no ``source`` when the metric has several sources: the **auto**
  series. For each day it uses the source with the most data that day (per metric:
  ``SeriesTable.weight``; ties go to the lowest source key), then buckets those day rows.
  Every bucket carries ``source_key`` (the source that supplied most of its days, ties to
  the lowest key) and ``mixed_sources`` (true when several sources supplied days);
* no ``source`` and exactly one source: that source (``selected_source`` = its key).

Reads never filter by ``method_version``: a refresh replaces every row of its range.
Decimals are returned as strings (exact NUMERIC text).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

import psycopg

from .common import FLAGS, MAX_DAY, MIN_DAY, is_source_key

RESOLUTIONS = ("day", "week", "month")
MAX_RANGE_DAYS = 3661
MAX_BUCKETS = 400
SOURCES_MAX = 100
AUTO = "auto"

BUCKET_SQL = {
    "day": "t.day",
    "week": "date_trunc('week', t.day::timestamp)::date",
    "month": "date_trunc('month', t.day::timestamp)::date",
}

AUTO_RULE = ("For each day the source with the most data that day is used (sleep: most recorded stage time; "
             "weight, heart rate and SpO2: most samples; blood pressure: most readings; activity: a value present, "
             "then the largest value; body measurements: most entries); ties go to the lowest source key. Each "
             "bucket names the source that supplied most of its days.")


class RangeError(ValueError):
    """Invalid range, resolution, source or bucket count (-> 400)."""


def begin_read(conn: psycopg.Connection, timeout: str = "5s") -> None:
    """One snapshot for all statements of a read (must be the first statement)."""
    if not conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute(f"SET LOCAL statement_timeout = '{timeout}'")


def exact(value):
    """NUMERIC as exact text; nested dicts/lists converted too."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: exact(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [exact(item) for item in value]
    return value


def check_day(value: date) -> date:
    if not isinstance(value, date) or isinstance(value, datetime) or not MIN_DAY <= value <= MAX_DAY:
        raise RangeError(f"dates must lie between {MIN_DAY} and {MAX_DAY}")
    return value


def check_source(value, allow_auto: bool = True) -> str | None:
    if value is None or (allow_auto and value == AUTO) or is_source_key(value):
        return value
    raise RangeError("source must be a 64-character hex key" + (" or auto" if allow_auto else ""))


def bucket_count(start: date, end: date, resolution: str) -> int:
    last = end - timedelta(days=1)
    if resolution == "day":
        return (end - start).days
    if resolution == "week":
        monday = start - timedelta(days=start.weekday())
        return (last - monday).days // 7 + 1
    return (last.year - start.year) * 12 + last.month - start.month + 1


def check_range(start: date, end: date, resolution: str = "day", max_days: int = MAX_RANGE_DAYS) -> tuple[date, date]:
    check_day(start)
    check_day(end)
    if resolution not in RESOLUTIONS:
        raise RangeError("resolution must be day, week or month")
    if not 1 <= (end - start).days <= max_days:
        raise RangeError(f"end must be 1 to {max_days} days after start (end is exclusive)")
    if bucket_count(start, end, resolution) > MAX_BUCKETS:
        raise RangeError(f"at most {MAX_BUCKETS} buckets; use a coarser resolution")
    return start, end


def bucket_end(bucket_start: date, resolution: str) -> date:
    if resolution == "day":
        return bucket_start + timedelta(days=1)
    if resolution == "week":
        return bucket_start + timedelta(days=7)
    return (bucket_start.replace(day=28) + timedelta(days=4)).replace(day=1)


def _flags_sql() -> str:
    parts = ", ".join(f"CASE WHEN bool_or('{flag}' = ANY(t.flags)) THEN '{flag}' END" for flag in sorted(FLAGS))
    return f"array_remove(ARRAY[{parts}]::text[], NULL) AS flags"


@dataclass(frozen=True)
class SeriesTable:
    """A derived table read as a series.

    ``weight``: ORDER BY terms (aggregates over one day's rows of one source, alias ``t``)
    ranking sources for the auto series, best first. ``aggregates``: bucket aggregate
    expressions over the chosen rows (alias ``t``). ``filter``: extra row condition (alias
    ``t``) with named parameters (e.g. the activity metric). ``device_columns``: columns
    naming the device and source of a series.
    """

    name: str
    table: str
    weight: str
    aggregates: str
    filter: str = "TRUE"
    device_columns: str = "device_code, source_code"
    has_flags: bool = True

    def _rows(self) -> str:
        return (f"FROM {self.table} t WHERE t.subject_key = %(subject)s AND t.day >= %(start)s "
                f"AND t.day < %(end)s AND {self.filter}")

    def series_sql(self, resolution: str, auto: bool) -> str:
        bucket = BUCKET_SQL[resolution]
        flags = (", " + _flags_sql()) if self.has_flags else ""
        if auto:
            chosen = f"""best AS (
                    SELECT DISTINCT ON (t.day) t.day, t.source_key {self._rows()}
                     GROUP BY t.day, t.source_key
                     ORDER BY t.day, {self.weight}, t.source_key),
                chosen AS (
                    SELECT t.* FROM {self.table} t JOIN best b ON b.day = t.day AND b.source_key = t.source_key
                     WHERE t.subject_key = %(subject)s AND t.day >= %(start)s AND t.day < %(end)s AND {self.filter})"""
        else:
            chosen = f"chosen AS (SELECT t.* {self._rows()} AND t.source_key = %(source)s)"
        return f"""WITH {chosen},
            bucketed AS (SELECT {bucket} AS bucket_start, t.* FROM chosen t),
            by_source AS (
                SELECT DISTINCT ON (bucket_start) bucket_start, source_key FROM (
                    SELECT bucket_start, source_key, count(DISTINCT day) AS days FROM bucketed
                     GROUP BY bucket_start, source_key) s
                 ORDER BY bucket_start, days DESC, source_key)
            SELECT t.bucket_start, {self.aggregates}{flags}, count(DISTINCT t.day) AS days,
                   min(s.source_key) AS source_key, count(DISTINCT t.source_key) > 1 AS mixed_sources,
                   max(t.refreshed_at) AS refreshed_at
              FROM bucketed t JOIN by_source s ON s.bucket_start = t.bucket_start
             GROUP BY t.bucket_start ORDER BY t.bucket_start LIMIT {MAX_BUCKETS}"""

    def _device_select(self) -> str:
        columns = [c.strip() for c in self.device_columns.split(",") if c.strip()]
        return "".join(f", t.{c}" for c in columns)

    def sources_sql(self) -> str:
        """Distinct sources by a loose index scan on (subject_key, source_key, day), each
        with its first/last day and the rows in the range (all index lookups)."""
        return f"""WITH RECURSIVE keys AS (
                (SELECT t.source_key FROM {self.table} t WHERE t.subject_key = %(subject)s AND {self.filter}
                  ORDER BY t.source_key LIMIT 1)
                UNION ALL
                SELECT (SELECT t.source_key FROM {self.table} t
                         WHERE t.subject_key = %(subject)s AND t.source_key > k.source_key AND {self.filter}
                         ORDER BY t.source_key LIMIT 1)
                  FROM keys k WHERE k.source_key IS NOT NULL)
            SELECT k.source_key, first_row.*,
                   (SELECT max(t.day) FROM {self.table} t
                     WHERE t.subject_key = %(subject)s AND t.source_key = k.source_key AND {self.filter}) AS last_day,
                   (SELECT count(*) FROM {self.table} t
                     WHERE t.subject_key = %(subject)s AND t.source_key = k.source_key AND t.day >= %(start)s
                       AND t.day < %(end)s AND {self.filter}) AS rows
              FROM keys k
              CROSS JOIN LATERAL (
                  SELECT t.day AS first_day{self._device_select()}
                    FROM {self.table} t
                   WHERE t.subject_key = %(subject)s AND t.source_key = k.source_key AND {self.filter}
                   ORDER BY t.day LIMIT 1) first_row
             WHERE k.source_key IS NOT NULL
             ORDER BY k.source_key LIMIT {SOURCES_MAX + 1}"""


def sources(conn, table: SeriesTable, subject: str, start: date, end: date, params: dict | None = None) -> dict:
    rows = conn.execute(table.sources_sql(), {"subject": subject, "start": start, "end": end,
                                              **(params or {})}).fetchall()
    return {"sources": rows[:SOURCES_MAX], "sources_truncated": len(rows) > SOURCES_MAX}


def select_source(requested: str | None, listed: list[dict]) -> str | None:
    """The explicit source, ``auto`` when several sources exist, the only source, or None."""
    if requested is not None:
        return requested
    if len(listed) == 1:
        return listed[0]["source_key"]
    return AUTO if listed else None


def read_series(conn, table: SeriesTable, subject: str, start: date, end: date, resolution: str,
                source: str | None = None, params: dict | None = None) -> dict:
    """``{start, end, resolution, sources, sources_truncated, selected_source, auto_rule, buckets}``."""
    check_range(start, end, resolution)
    check_source(source)
    begin_read(conn)
    listing = sources(conn, table, subject, start, end, params)
    selected = select_source(source, listing["sources"])
    buckets = []
    if selected is not None:
        query_params = {"subject": subject, "start": start, "end": end, "source": selected, **(params or {})}
        buckets = conn.execute(table.series_sql(resolution, selected == AUTO), query_params).fetchall()
        for row in buckets:
            row["start"] = max(start, row["bucket_start"])
            row["end"] = min(end, bucket_end(row["bucket_start"], resolution))
    return {"start": start, "end": end, "resolution": resolution, **listing, "selected_source": selected,
            "auto_rule": AUTO_RULE if selected == AUTO else None, "buckets": exact(buckets)}


def resolve_day_source(conn, table: SeriesTable, subject: str, day: date, source: str | None,
                       params: dict | None = None) -> str | None:
    """For day reads: the explicit source, or (auto/None) the day's best source by the same
    rule as the auto series."""
    check_source(source)
    if source is not None and source != AUTO:
        return source
    row = conn.execute(
        f"""SELECT t.source_key FROM {table.table} t
             WHERE t.subject_key = %(subject)s AND t.day = %(day)s AND {table.filter}
             GROUP BY t.source_key ORDER BY {table.weight}, t.source_key LIMIT 1""",
        {"subject": subject, "day": day, **(params or {})}).fetchone()
    return row["source_key"] if row else None
