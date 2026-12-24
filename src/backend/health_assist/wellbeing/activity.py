"""Activity reads (primary data, no refresh): rings per day, hours, workouts, workout HR.

Activity rows come from bundles (Huawei export) and from the Apple Health sync
(``device_sync/activity.py``, method ``apple-health-sync-v1``); both are carried in bundles; they are read
as stored with the wellbeing.md §3 defaults applied at read time:

* Flags (``partial`` and the import quality flags) are informational and never hide a
  value. The legacy read-time domain check per row is dropped: insert triggers already
  guarantee that every activity row cites wellbeing evidence.
* ``hourly_complete`` (decided): the day's hourly buckets of the series are contiguous
  (each ends where the next starts), start at local 00:00 and end at the next local 00:00,
  and the list is not truncated. ``partial`` flags on hours do not matter (the legacy rule
  required non-partial hours, which the importer never wrote, so it was always false).
  ``hourly_total`` and ``day_total`` are reported side by side.
* Goals come from the profile (``profile.DEFAULT_ACTIVITY_GOALS`` when unset), apply to
  every date, and exist for move (kcal) and steps; exercise has none.
* Workouts shorter than 2 minutes are hidden from lists (``hidden_workouts`` counts them).
* Workout heart-rate samples are stored as ``[epoch_ms, bpm]`` pairs (the legacy importer's
  format, carried by bundles). Reads convert them to ``{t, bpm}`` with ``t`` = seconds since
  the workout's ``start_at`` (exact, decimals for sub-second offsets); entries that are not a
  pair of numbers with ``0 < bpm <= 1000`` are skipped and counted in ``excluded``.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone

from .. import profile
from . import series
from .common import ACTIVITY_METHOD

METRICS = ("move", "exercise", "steps")
UNITS = {"move": "kcal", "exercise": "min", "steps": "count"}
REPORTED = "(w.duration_ms IS NULL OR w.duration_ms >= 120000)"
HOURS_MAX = 26
WORKOUTS_MAX = 100
WORKOUT_HR_SAMPLES_MAX = 5000

# Auto source per day: the phone's own counts (Apple Health source ``com.apple.health.<device>``)
# only when no other source has the day (decided: the watch wins every day it has data, the
# iPhone fills days without it; never mixed within a day); then a value present, the largest.
PHONE_LAST = ("(SELECT count(*) FROM wellbeing.activity_sources s WHERE s.subject_key = %(subject)s "
              "AND s.source_key = t.source_key AND s.source_code LIKE 'com.apple.health.%%')")
SERIES = series.SeriesTable(
    name="activity", table="wellbeing.activity_days", filter="t.metric = %(metric)s",
    weight=f"{PHONE_LAST}, count(t.value_num) DESC, max(t.value_num) DESC NULLS LAST",
    aggregates="""sum(t.value_num) AS total, round(avg(t.value_num), 1) AS average,
                  count(t.value_num) AS observed_days, count(*) FILTER (WHERE t.value_num IS NULL) AS unavailable_days,
                  min(t.unit) AS unit""",
    device_columns="")
DAY_SERIES = series.SeriesTable(
    name="activity_day", table="wellbeing.activity_days", filter="TRUE",
    weight=f"{PHONE_LAST}, count(t.value_num) DESC, max(t.value_num) DESC NULLS LAST", aggregates="count(*) AS n",
    device_columns="")


def check_metric(metric: str) -> str:
    if metric not in METRICS:
        raise series.RangeError("metric must be move, exercise or steps")
    return metric


def goals(conn, subject: str) -> dict:
    current = profile._activity_goals(conn, subject)
    return {"move": current["move_kcal"], "steps": current["steps"], "exercise": None,
            "is_default": current["is_default"], "revision": current["revision"]}


def goal_for(metric: str, current: dict) -> int | None:
    return current.get(metric)


def _describe_sources(conn, subject: str, listed: list[dict]) -> list[dict]:
    if not listed:
        return listed
    rows = conn.execute(
        """SELECT source_key, device_code, source_code, method_version, unit_basis FROM wellbeing.activity_sources
            WHERE subject_key = %s AND source_key = ANY(%s)""",
        (subject, [row["source_key"] for row in listed])).fetchall()
    found = {row["source_key"]: row for row in rows}
    return [{**row, **{k: v for k, v in found.get(row["source_key"], {}).items() if k != "source_key"}}
            for row in listed]


def hourly_status(buckets: list[dict], truncated: bool) -> dict:
    """``hourly_complete``: contiguous local hours from 00:00 to the next 00:00, not truncated."""
    conflict = any(b["bucket_start"] < a["end_at"] for a, b in zip(buckets, buckets[1:]))
    complete = False
    if buckets and not truncated and not conflict:
        first = buckets[0]["bucket_start"] + timedelta(minutes=buckets[0]["utc_offset_minutes"])
        last = buckets[-1]["end_at"] + timedelta(minutes=buckets[-1]["utc_offset_minutes"])
        complete = (first.time().isoformat() == "00:00:00" and last.time().isoformat() == "00:00:00"
                    and last.date() == first.date() + timedelta(days=1)
                    and all(a["end_at"] == b["bucket_start"] for a, b in zip(buckets, buckets[1:])))
    return {"hourly_complete": complete, "hourly_conflict": conflict, "hourly_truncated": truncated}


def _hour_source(conn, subject: str, day: date, metric: str, source: str | None) -> str | None:
    chosen = series.resolve_day_source(conn, SERIES, subject, day, source, {"metric": metric})
    if chosen is None:
        row = conn.execute(
            """SELECT source_key FROM wellbeing.activity_hours WHERE subject_key = %s AND day = %s AND metric = %s
                GROUP BY source_key ORDER BY count(*) DESC, source_key LIMIT 1""", (subject, day, metric)).fetchone()
        chosen = row["source_key"] if row else None
    return chosen


def read_hours(conn, subject: str, day: date, metric: str, source: str | None) -> dict:
    series.begin_read(conn)
    listing = series.sources(conn, SERIES, subject, day, day + timedelta(days=1), {"metric": metric})
    chosen = _hour_source(conn, subject, day, metric, source)
    rows = []
    if chosen is not None:
        rows = conn.execute(
            """SELECT h.start_at AS bucket_start, h.end_at, h.utc_offset_minutes, h.offset_assumed, h.value_num,
                      h.unit, h.method_version, h.flags,
                      to_char((h.start_at AT TIME ZONE 'UTC') + h.utc_offset_minutes * interval '1 minute', 'HH24:MI')
                          AS local_time
                 FROM wellbeing.activity_hours h
                WHERE h.subject_key = %s AND h.source_key = %s AND h.day = %s AND h.metric = %s
                ORDER BY h.start_at LIMIT %s""", (subject, chosen, day, metric, HOURS_MAX + 1)).fetchall()
    buckets = rows[:HOURS_MAX]
    status = hourly_status(buckets, len(rows) > HOURS_MAX)
    day_total = None
    if chosen is not None:
        row = conn.execute("SELECT value_num FROM wellbeing.activity_days WHERE subject_key = %s AND source_key = %s "
                           "AND day = %s AND metric = %s", (subject, chosen, day, metric)).fetchone()
        day_total = row["value_num"] if row else None
    return series.exact({
        "start": day, "end": day + timedelta(days=1), "resolution": "hour",
        "sources": _describe_sources(conn, subject, listing["sources"]),
        "sources_truncated": listing["sources_truncated"],
        "selected_source": series.select_source(source, listing["sources"]),
        "source_key": chosen, "buckets": buckets, **status,
        "hourly_total": sum((b["value_num"] for b in buckets), start=0) if buckets else None, "day_total": day_total})


def _breakdown(conn, subject: str, start: date, end: date, source: str | None) -> list[dict]:
    if source is None:
        return []
    return conn.execute(
        f"""WITH grouped AS (
                SELECT w.activity, count(*) AS workouts, sum(w.duration_ms) AS duration_ms,
                       count(*) FILTER (WHERE w.duration_ms IS NULL) AS unknown_durations
                  FROM wellbeing.activity_workouts w
                 WHERE w.subject_key = %s AND w.source_key = %s AND w.day >= %s AND w.day < %s AND {REPORTED}
                 GROUP BY w.activity)
            SELECT *, round(100.0 * duration_ms / NULLIF(sum(duration_ms) OVER (), 0), 1) AS percentage
              FROM grouped ORDER BY duration_ms DESC NULLS LAST, activity""", (subject, source, start, end)).fetchall()


def read_series(conn, subject: str, start: date, end: date, resolution: str, metric: str,
                source: str | None) -> dict:
    """Series (day/week/month; ``hour`` needs exactly one day), with summary, workout
    breakdown and the goal line."""
    check_metric(metric)
    if resolution == "hour":
        series.check_range(start, end, "day")
        if (end - start).days != 1:
            raise series.RangeError("hourly activity needs exactly one day (end = start + 1)")
        result = read_hours(conn, subject, start, metric, source)
        current = goals(conn, subject)
        return {**result, "metric": metric, "unit": UNITS[metric], "method": ACTIVITY_METHOD,
                "goal": goal_for(metric, current), "goal_is_default": current["is_default"], "summary": None,
                "breakdown": []}
    result = series.read_series(conn, SERIES, subject, start, end, resolution, source, {"metric": metric})
    result["sources"] = _describe_sources(conn, subject, result["sources"])
    current = goals(conn, subject)
    goal = goal_for(metric, current)
    buckets = result["buckets"]
    dominant = result["selected_source"]
    if dominant == series.AUTO:
        counts: dict[str, int] = {}
        for row in buckets:
            counts[row["source_key"]] = counts.get(row["source_key"], 0) + row["days"]
        dominant = min(counts, key=lambda key: (-counts[key], key)) if counts else None
    summary = None
    if buckets:
        from decimal import Decimal
        totals = [Decimal(row["total"]) for row in buckets if row["total"] is not None]
        observed = sum(row["observed_days"] for row in buckets)
        summary = series.exact({"total": sum(totals, Decimal(0)) if totals else None, "observed_days": observed,
                                "unavailable_days": sum(row["unavailable_days"] for row in buckets),
                                "average": (sum(totals, Decimal(0)) / observed).quantize(Decimal("0.1"))
                                if observed else None})
    return {**result, "metric": metric, "unit": UNITS[metric], "method": ACTIVITY_METHOD, "goal": goal,
            "goal_is_default": current["is_default"], "summary": summary,
            "breakdown": series.exact(_breakdown(conn, subject, start, end, dominant)), "breakdown_source": dominant,
            "hourly_complete": None, "hourly_conflict": None, "hourly_truncated": None}


def day_detail(conn, subject: str, day: date, source: str | None, after: str | None = None,
               limit: int = 50) -> dict:
    """Ring values of one day and series, plus its reported workouts (paged by key)."""
    series.begin_read(conn)
    chosen = series.resolve_day_source(conn, DAY_SERIES, subject, day, source)
    current = goals(conn, subject)
    result = {"day": day, "source_key": chosen, "summaries": [], "workouts": [], "reported_workouts": 0,
              "hidden_workouts": 0, "next_workout": None, "goals": current}
    if chosen is None:
        return result
    summaries = conn.execute(
        """SELECT metric, unit, value_num, unavailable_reason, flags, refreshed_at FROM wellbeing.activity_days
            WHERE subject_key = %s AND day = %s AND source_key = %s ORDER BY metric""",
        (subject, day, chosen)).fetchall()
    for row in summaries:
        row["goal"] = goal_for(row["metric"], current)
    workouts = conn.execute(
        f"""SELECT w.workout_key, w.activity, w.start_at, w.end_at, w.utc_offset_minutes, w.offset_assumed,
                   w.duration_ms, w.calories_kcal, w.steps, w.distance_m, w.average_pulse, w.flags
              FROM wellbeing.activity_workouts w
             WHERE w.subject_key = %s AND w.day = %s AND w.source_key = %s AND {REPORTED}
               AND (%s::text IS NULL OR w.workout_key > %s) ORDER BY w.workout_key LIMIT %s""",
        (subject, day, chosen, after, after, limit + 1)).fetchall()
    counts = conn.execute(
        f"""SELECT count(*) FILTER (WHERE {REPORTED}) AS reported_workouts,
                   count(*) FILTER (WHERE NOT {REPORTED}) AS hidden_workouts
              FROM wellbeing.activity_workouts w WHERE w.subject_key = %s AND w.day = %s AND w.source_key = %s""",
        (subject, day, chosen)).fetchone()
    return series.exact({**result, "summaries": summaries, "workouts": workouts[:limit], **counts,
                         "next_workout": workouts[limit - 1]["workout_key"] if len(workouts) > limit else None})


def workout(conn, subject: str, source: str, workout_key: str) -> dict | None:
    series.begin_read(conn)
    row = conn.execute(
        f"""SELECT w.*, f.path, f.sha256, r.record_key, r.type_code FROM wellbeing.activity_workouts w
              JOIN health.source_records r ON r.id = w.record_id AND r.subject_key = w.subject_key
              JOIN health.source_files f ON f.id = r.source_file_id AND f.subject_key = r.subject_key
             WHERE w.subject_key = %s AND w.source_key = %s AND w.workout_key = %s AND {REPORTED}""",
        (subject, source, workout_key)).fetchone()
    if row is None:
        return None
    row.pop("subject_key", None)
    row.pop("record_id", None)
    return series.exact(row)


def workout_heart_rate(conn, subject: str, source: str, workout_key: str) -> dict | None:
    series.begin_read(conn)
    row = conn.execute(
        f"""SELECT w.start_at, w.end_at, w.utc_offset_minutes, w.average_pulse,
                   w.raw_values -> 'summaryData' -> 'maxHeartRate' AS maximum_pulse,
                   h.method_version, h.samples, h.excluded_count
              FROM wellbeing.activity_workouts w
              LEFT JOIN wellbeing.workout_heart_rate h
                ON (h.subject_key, h.source_key, h.workout_key) = (w.subject_key, w.source_key, w.workout_key)
             WHERE w.subject_key = %s AND w.source_key = %s AND w.workout_key = %s AND {REPORTED}
             ORDER BY h.method_version DESC NULLS LAST LIMIT 1""", (subject, source, workout_key)).fetchone()
    if row is None:
        return None
    maximum = row["maximum_pulse"]
    if isinstance(maximum, bool) or not isinstance(maximum, int) or not 0 < maximum <= 1000:
        row["maximum_pulse"] = None
    samples, excluded = workout_samples(row["samples"] or [], row["start_at"])
    row["samples"] = samples[:WORKOUT_HR_SAMPLES_MAX]
    row["truncated"] = len(samples) > WORKOUT_HR_SAMPLES_MAX
    row["excluded"] = excluded
    return series.exact(row)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _finite_number(value) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and math.isfinite(value))


def workout_samples(stored, start_at: datetime) -> tuple[list[dict], int]:
    """Stored ``[epoch_ms, bpm]`` pairs → ``[{t: seconds since start_at, bpm}]`` and the
    number of malformed entries skipped (not pairs, not numbers, bpm outside 0–1000]."""
    if not isinstance(stored, list):
        return [], 0
    delta = start_at - _EPOCH
    start_ms = delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000
    samples, excluded = [], 0
    for item in stored:
        if (not isinstance(item, list) or len(item) != 2 or not all(_finite_number(value) for value in item)
                or not 0 < item[1] <= 1000):
            excluded += 1
            continue
        offset = item[0] - start_ms
        if isinstance(offset, int):
            t = offset // 1000 if offset % 1000 == 0 else offset / 1000
        else:
            t = round(offset / 1000, 3)
        samples.append({"t": t, "bpm": item[1]})
    return samples, excluded


def overview(conn, subject: str, today: date) -> dict:
    """Today's and yesterday's ring values (best source per day) against the goals."""
    current = goals(conn, subject)
    result = {"goals": current}
    for label, day in (("today", today), ("yesterday", today - timedelta(days=1))):
        chosen = series.resolve_day_source(conn, DAY_SERIES, subject, day, None)
        values = {}
        if chosen is not None:
            values = {row["metric"]: row for row in conn.execute(
                "SELECT metric, value_num, unit FROM wellbeing.activity_days WHERE subject_key = %s AND day = %s "
                "AND source_key = %s", (subject, day, chosen)).fetchall()}
        result[label] = series.exact({
            "date": day, "source_key": chosen, "domain": "wellbeing",
            **{metric: {"value": values[metric]["value_num"] if metric in values else None, "unit": UNITS[metric],
                        "goal": goal_for(metric, current)} for metric in METRICS}})
    return result


def empty_overview() -> dict:
    return {"goals": None, "today": None, "yesterday": None}
