"""Apple Health activity series: steps, move (active energy) and exercise from synced samples.

Rebuilt from the preferred ``activity.*`` observations of ingest ``apple_health_sync`` (never
from the Huawei export rows, which stay as imported). One series per (device, source app), so
the iPhone and the watch app are never summed (wellbeing.md §4.8):

* A sample is split at local hour boundaries proportionally to its duration (the last piece
  takes the rounding remainder, so the pieces add up to the sample); a sample without
  duration counts in the hour of its start. Steps stay whole numbers.
* Local time is the home time zone at the instant (PulsHealth has no measurement offset):
  hours carry ``offset_assumed``.
* ``activity_hours`` holds the hour sums (``record_id``: the first contributing record),
  ``activity_days`` the day sums. No evidence links per sample: the contributing records are
  the preferred observations of the series in that hour. Method ``apple-health-sync-v1``.
* A rebuild replaces the rows of its days for every Apple Health series of the subject.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ..wellbeing.common import MAX_DAY, MIN_DAY, source_key, zone_offset_minutes
from ..wellbeing.refresh import check_range, home_zone

METHOD = "apple-health-sync-v1"
METRICS = {"activity.steps": ("steps", "count"), "activity.move": ("move", "kcal"),
           "activity.exercise": ("exercise", "min")}
QUANTUM = {"steps": Decimal(1), "move": Decimal("0.001"), "exercise": Decimal("0.001")}
CHUNK_DAYS = 31
HOUR = timedelta(hours=1)


def hour_pieces(start: datetime, end: datetime, zone: str) -> list[tuple[datetime, int, timedelta]]:
    """(UTC start of the local hour, offset minutes, duration inside it) of an interval."""
    if end <= start:
        offset = zone_offset_minutes(zone, start)
        return [(_hour_start(start, offset), offset, timedelta(0))]
    pieces, cursor = [], start
    while cursor < end:
        offset = zone_offset_minutes(zone, cursor)
        hour = _hour_start(cursor, offset)
        piece_end = min(end, hour + HOUR)
        pieces.append((hour, offset, piece_end - cursor))
        cursor = piece_end
    return pieces


def _hour_start(instant: datetime, offset: int) -> datetime:
    local = instant.astimezone(timezone.utc) + timedelta(minutes=offset)
    return local.replace(minute=0, second=0, microsecond=0) - timedelta(minutes=offset)


def split(value: Decimal, pieces: list[tuple[datetime, int, timedelta]], quantum: Decimal) -> list[Decimal]:
    """Shares of ``value`` per piece by duration, quantized; the last takes the remainder."""
    total = sum((p[2] for p in pieces), timedelta(0))
    if total <= timedelta(0):
        return [value] + [Decimal(0)] * (len(pieces) - 1)
    shares, assigned = [], Decimal(0)
    for index, piece in enumerate(pieces):
        if index == len(pieces) - 1:
            shares.append(value - assigned)
        else:
            share = (value * Decimal(piece[2].total_seconds()) / Decimal(total.total_seconds())).quantize(quantum)
            shares.append(share)
            assigned += share
    return shares


def derive(rows: list[dict], zone: str, start: date, end: date) -> dict:
    """``{sources, hours, days, excluded}`` for local days in [start, end]."""
    hours: dict[tuple, dict] = {}
    sources: dict[str, tuple[str, str]] = {}
    excluded = 0
    for row in rows:
        metric, unit = METRICS[row["metric"]]
        if row["unit"] != unit or row["value_num"] is None or row["value_num"] < 0:
            excluded += 1
            continue
        key = source_key("activity", ingest_source="apple_health_sync", device_code=row["device_code"],
                         source_code=row["source_code"])
        sources[key] = (row["device_code"], row["source_code"])
        value = Decimal(row["value_num"])
        if metric == "steps":
            value = value.quantize(Decimal(1))
        pieces = hour_pieces(row["start_at"], row["end_at"] or row["start_at"], zone)
        for (hour, offset, _), share in zip(pieces, split(value, pieces, QUANTUM[metric])):
            day = (hour + timedelta(minutes=offset)).date()
            if not start <= day <= end:
                continue
            item = hours.setdefault((key, metric, hour), {
                "source_key": key, "metric": metric, "unit": unit, "day": day, "start_at": hour,
                "end_at": hour + HOUR, "offset": offset, "value": Decimal(0), "record_id": row["record_id"]})
            item["value"] += share
            item["record_id"] = min(item["record_id"], row["record_id"])
    days: dict[tuple, dict] = {}
    for item in hours.values():
        day = days.setdefault((item["source_key"], item["metric"], item["day"]), {
            "source_key": item["source_key"], "metric": item["metric"], "unit": item["unit"], "day": item["day"],
            "value": Decimal(0)})
        day["value"] += item["value"]
    return {"sources": sources, "hours": list(hours.values()), "days": list(days.values()), "excluded": excluded}


def _load(conn, subject: str, start: date, end: date) -> list[dict]:
    low = datetime.combine(start - timedelta(days=1), datetime.min.time(), timezone.utc)
    high = datetime.combine(end + timedelta(days=2), datetime.min.time(), timezone.utc)
    return conn.execute(
        """SELECT o.metric, o.value_num, o.unit, o.start_at, o.end_at, o.device_code, o.source_code,
                  min(os.record_id) AS record_id
             FROM health.observations o JOIN health.observation_sources os ON os.observation_id = o.id
            WHERE o.subject_key = %s AND o.ingest_source = 'apple_health_sync' AND o.evidence_domain = 'wellbeing'
              AND o.is_preferred AND o.quality_status = 'valid' AND o.metric = ANY(%s)
              AND o.start_at < %s AND coalesce(o.end_at, o.start_at) >= %s
              AND o.device_code IS NOT NULL AND o.source_code IS NOT NULL
            GROUP BY o.id ORDER BY o.start_at, o.id""", (subject, list(METRICS), high, low)).fetchall()


def _write(conn, subject: str, start: date, end: date, derived: dict) -> tuple[int, int]:
    deleted = 0
    for table in ("wellbeing.activity_hours", "wellbeing.activity_days"):
        deleted += conn.execute(
            f"""DELETE FROM {table} t WHERE t.subject_key = %s AND t.day BETWEEN %s AND %s
                  AND t.source_key IN (SELECT s.source_key FROM wellbeing.activity_sources s
                                        WHERE s.subject_key = %s AND s.method_version = %s)""",
            (subject, start, end, subject, METHOD)).rowcount
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO wellbeing.activity_sources (subject_key, source_key, device_code, source_code,
                   method_version, unit_basis) VALUES (%s, %s, %s, %s, %s, 'source') ON CONFLICT DO NOTHING""",
            [(subject, key, device, source, METHOD) for key, (device, source) in derived["sources"].items()])
        cur.executemany(
            """INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at,
                   end_at, utc_offset_minutes, offset_assumed, unit, value_num, record_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, true, %s, %s, %s)""",
            [(subject, h["source_key"], METHOD, h["day"], h["metric"], h["start_at"], h["end_at"], h["offset"],
              h["unit"], h["value"], h["record_id"]) for h in derived["hours"]])
        cur.executemany(
            """INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            [(subject, d["source_key"], d["day"], d["metric"], d["unit"], d["value"]) for d in derived["days"]])
    return deleted, len(derived["days"]) + len(derived["hours"])


def _history(conn, subject: str) -> tuple[date, date] | None:
    """First and last day of the synced activity observations and of the derived rows."""
    low, high = None, None
    for query, params in (
            ("SELECT min(start_at)::date - 1 AS low, max(coalesce(end_at, start_at))::date + 1 AS high "
             "FROM health.observations WHERE subject_key = %s AND metric = ANY(%s) "
             "AND ingest_source = 'apple_health_sync'", (subject, list(METRICS))),
            ("SELECT min(d.day) AS low, max(d.day) AS high FROM wellbeing.activity_days d "
             "JOIN wellbeing.activity_sources s USING (subject_key, source_key) "
             "WHERE d.subject_key = %s AND s.method_version = %s", (subject, METHOD))):
        row = conn.execute(query, params).fetchone()
        if row["low"] is not None:
            low = row["low"] if low is None else min(low, row["low"])
            high = row["high"] if high is None else max(high, row["high"])
    conn.commit()
    return None if low is None else (max(low, MIN_DAY), min(high, MAX_DAY))


def rebuild(conn, subject: str, start: date | None = None, end: date | None = None, progress=None) -> dict:
    """Rebuild the Apple Health activity rows of ``subject`` for local days [start, end] (both
    None: the full history), in committed chunks of 31 days. Returns the same report as the
    other metrics (wellbeing/refresh.py); ``progress`` gets one line per chunk."""
    start, end = check_range(start, end)
    zone = home_zone(conn, subject)
    report = {"method": METHOD, "start": None, "end": None, "batches": 0, "inputs": 0, "rows_written": 0,
              "rows_deleted": 0, "excluded": {}, "flags": {}}
    if start is None:
        bounds = _history(conn, subject)
        if bounds is None:
            if progress:
                progress("activity: no Apple Health data")
            return report
        start, end = bounds
    report["start"], report["end"] = start, end
    excluded = 0
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + timedelta(days=CHUNK_DAYS - 1))
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(ops.lock_id('activity_import'))")
            rows = _load(conn, subject, cursor, chunk_end)
            derived = derive(rows, zone, cursor, chunk_end)
            deleted, written = _write(conn, subject, cursor, chunk_end, derived)
        report["batches"] += 1
        report["inputs"] += len(rows)
        report["rows_written"] += written
        report["rows_deleted"] += deleted
        excluded += derived["excluded"]
        if progress:
            progress(f"activity: {cursor}..{chunk_end} done, rows {written}, rows deleted {deleted}")
        cursor = chunk_end + timedelta(days=1)
    if excluded:
        report["excluded"] = {"invalid_value_or_unit": excluded}
    return report
