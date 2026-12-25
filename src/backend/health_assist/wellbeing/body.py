"""Body measurements (wellbeing.md §4.7): manual entry and body-composition reads.

Measurements are wellbeing observations (device imports or manual entries):

| Metric                                        | Unit |
|-----------------------------------------------|------|
| ``body_weight``                               | kg   |
| ``body_composition.fat_percentage``           | %    |
| ``body_composition.waist_circumference``      | cm   |

Muscle mass and body water are not offered: neither Apple Health nor the Huawei data has them.
The schema still accepts both metrics, and stored values stay.

**Manual entry** goes through ``wellbeing.add_body_measurement()`` (SECURITY DEFINER,
``health_web_write``): it stores an observation with ``origin='manual'``, ingest source
``manual_entry``, and a provenance source record ``manual entry`` whose payload names the
actor and the entry time. Entries are never edited; a newer entry for the same day wins
in reads. A body-weight entry also queues a ``refresh_wellbeing`` job for that day (best
effort, in the same transaction through a savepoint) so the weight series picks it up;
when the queue is full the entry is still saved and the response says so.

**Reads** (body composition; body weight has its own derived series in weight.py) come
straight from the observations: per day and source the latest value (day = collection
date, else the UTC date of the instant), buckets show the latest day of the bucket plus
min/max, and the auto source picks per day the source with the most entries. BMI is never
stored: weight.py computes it at read time.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

import psycopg

from . import series
from .common import source_key

UNITS = {
    "body_weight": "kg",
    "body_composition.fat_percentage": "%",
    "body_composition.waist_circumference": "cm",
}
METRICS = tuple(UNITS)
COMPOSITION = tuple(m for m in METRICS if m != "body_weight")
REFRESH_REASON = "manual body weight entry"


class MeasurementInvalid(Exception):
    """The database function rejected the entry (range, day, metric, subject)."""


def add_measurement(conn: psycopg.Connection, subject: str, metric: str, day: date, value: Decimal,
                    actor: str) -> dict:
    """Save one manual entry; returns ``{status, observation_id, metric, unit, day, value,
    entered_at, entered_by, refresh}``. Raises MeasurementInvalid."""
    row = conn.execute("SELECT status, observation_id, entered_at FROM wellbeing.add_body_measurement(%s, %s, %s, %s, %s)",
                       (subject, metric, day, value, actor)).fetchone()
    if row["status"] != "saved":
        raise MeasurementInvalid(row["status"])
    refresh = None
    if metric == "body_weight":
        refresh = {"queued": False, "job_id": None, "reason": None}
        try:
            with conn.transaction():
                job = conn.execute(
                    "SELECT id FROM ops.request_job(%s, 'refresh_wellbeing', %s, %s::jsonb, %s, %s)",
                    (uuid.uuid4(), subject, series_params(day), actor, REFRESH_REASON)).fetchone()
            refresh = {"queued": True, "job_id": str(job["id"]), "reason": None}
        except psycopg.errors.ProgramLimitExceeded:  # 53400: queue full
            refresh["reason"] = "queue_full"
    return {"status": "saved", "observation_id": row["observation_id"], "metric": metric, "unit": UNITS[metric],
            "day": day, "value": str(value), "entered_at": row["entered_at"], "entered_by": actor,
            "refresh": refresh}


def series_params(day: date) -> str:
    return '{"metric": "weight", "start": "%s", "end": "%s"}' % (day.isoformat(), day.isoformat())


# ---- Reads ----------------------------------------------------------------------------------

_DAY_ROWS = """SELECT DISTINCT ON (day, o.ingest_source, o.device_code, o.source_code)
                      COALESCE(o.collection_date, (o.start_at AT TIME ZONE 'UTC')::date) AS day,
                      o.id, o.value_num, o.unit, o.unit_status, o.origin, o.ingest_source, o.device_code, o.source_code,
                      o.start_at, count(*) OVER (PARTITION BY COALESCE(o.collection_date,
                          (o.start_at AT TIME ZONE 'UTC')::date), o.ingest_source, o.device_code, o.source_code) AS entries
                 FROM health.observations o
                WHERE o.subject_key = %(subject)s AND o.metric = %(metric)s AND o.evidence_domain = 'wellbeing'
                  AND o.is_preferred AND o.quality_status = 'valid' AND o.qualifier = '=' AND o.value_num IS NOT NULL
                  AND ((o.collection_date >= %(start)s AND o.collection_date < %(end)s)
                       OR (o.collection_date IS NULL AND o.start_at >= %(start)s::timestamptz
                           AND o.start_at < %(end)s::timestamptz))
                ORDER BY day, o.ingest_source, o.device_code, o.source_code, o.start_at DESC NULLS LAST, o.id DESC"""


def check_metric(metric: str, composition_only: bool = False) -> str:
    allowed = COMPOSITION if composition_only else METRICS
    if metric not in allowed:
        raise series.RangeError("measurement must be one of " + ", ".join(allowed))
    return metric


def _key(metric: str, row: dict) -> str:
    return source_key(metric, ingest_source=row["ingest_source"], device_code=row["device_code"] or "unknown",
                      source_code=row["source_code"] or "unknown")


def read_series(conn, subject: str, metric: str, start: date, end: date, resolution: str,
                source: str | None) -> dict:
    """Body-measurement series of one metric (shape as the derived series)."""
    check_metric(metric)
    series.check_range(start, end, resolution)
    series.check_source(source)
    series.begin_read(conn)
    rows = conn.execute(_DAY_ROWS, {"subject": subject, "metric": metric, "start": start, "end": end}).fetchall()
    sources: dict[str, dict] = {}
    for row in rows:
        row["source_key"] = _key(metric, row)
        entry = sources.setdefault(row["source_key"], {
            "source_key": row["source_key"], "ingest_source": row["ingest_source"], "device_code": row["device_code"],
            "source_code": row["source_code"], "first_day": row["day"], "last_day": row["day"], "rows": 0})
        entry["first_day"], entry["last_day"] = min(entry["first_day"], row["day"]), max(entry["last_day"], row["day"])
        entry["rows"] += 1
    listed = sorted(sources.values(), key=lambda item: item["source_key"])
    selected = series.select_source(source, listed)
    by_day: dict[date, list] = defaultdict(list)
    for row in rows:
        by_day[row["day"]].append(row)
    chosen = []
    for day, items in sorted(by_day.items()):
        if selected == series.AUTO:
            chosen.append(min(items, key=lambda item: (-item["entries"], item["source_key"])))
        else:
            chosen.extend(item for item in items if item["source_key"] == selected)
    buckets: dict[date, list] = defaultdict(list)
    for row in chosen:
        buckets[_bucket_start(row["day"], resolution)].append(row)
    result = []
    for bucket_start, items in sorted(buckets.items()):
        latest = max(items, key=lambda item: item["day"])
        counts: dict[str, int] = defaultdict(int)
        for item in items:
            counts[item["source_key"]] += 1
        result.append({"bucket_start": bucket_start, "start": max(start, bucket_start),
                       "end": min(end, series.bucket_end(bucket_start, resolution)),
                       "value_num": latest["value_num"], "latest_day": latest["day"],
                       "minimum": min(i["value_num"] for i in items), "maximum": max(i["value_num"] for i in items),
                       "days": len({i["day"] for i in items}), "unit": UNITS[metric],
                       "source_key": min(counts, key=lambda key: (-counts[key], key)),
                       "mixed_sources": len(counts) > 1,
                       "origins": sorted({i["origin"] for i in items})})
    return series.exact({"metric": metric, "unit": UNITS[metric], "start": start, "end": end,
                         "resolution": resolution, "sources": listed[:series.SOURCES_MAX],
                         "sources_truncated": len(listed) > series.SOURCES_MAX, "selected_source": selected,
                         "auto_rule": series.AUTO_RULE if selected == series.AUTO else None, "buckets": result})


def _bucket_start(day: date, resolution: str) -> date:
    if resolution == "week":
        return day - timedelta(days=day.weekday())
    if resolution == "month":
        return day.replace(day=1)
    return day


def latest(conn, subject: str, metrics=METRICS) -> dict:
    """Per metric the newest value across sources (latest day, then latest entry):
    ``{metric: {value, unit, date, origin, source, source_key, observation_id} | null}``."""
    series.begin_read(conn)
    result = {}
    for metric in metrics:
        row = conn.execute(
            """SELECT o.id, o.value_num, o.unit, o.origin, o.ingest_source, o.device_code, o.source_code,
                      COALESCE(o.collection_date, (o.start_at AT TIME ZONE 'UTC')::date) AS day, o.start_at
                 FROM health.observations o
                WHERE o.subject_key = %s AND o.metric = %s AND o.evidence_domain = 'wellbeing' AND o.is_preferred
                  AND o.quality_status = 'valid' AND o.qualifier = '=' AND o.value_num IS NOT NULL
                ORDER BY o.collection_date DESC NULLS LAST, o.start_at DESC NULLS LAST, o.id DESC LIMIT 1""",
            (subject, metric)).fetchone()
        result[metric] = None if row is None else series.exact({
            "value": row["value_num"], "unit": UNITS[metric], "date": row["day"], "origin": row["origin"],
            "source": row["ingest_source"], "source_key": _key(metric, row), "observation_id": row["id"],
            "domain": "wellbeing"})
    return result


def entries(conn, subject: str, day: date, metric: str | None = None) -> list[dict]:
    """Manual entries of one day (newest first) with the actor and entry time from their
    provenance record."""
    return series.exact(conn.execute(
        """SELECT o.id AS observation_id, o.metric, o.value_num, o.unit, o.collection_date AS day,
                  sr.payload ->> 'entered_by' AS entered_by, sf.imported_at AS entered_at
             FROM health.observations o
             JOIN health.observation_sources os ON os.observation_id = o.id AND os.subject_key = o.subject_key
             JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
             JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
            WHERE o.subject_key = %s AND o.collection_date = %s AND o.ingest_source = 'manual_entry'
              AND o.metric = ANY(%s) AND sr.type_code = 'manual entry'
            ORDER BY o.id DESC LIMIT 100""",
        (subject, day, [metric] if metric else list(METRICS))).fetchall())
