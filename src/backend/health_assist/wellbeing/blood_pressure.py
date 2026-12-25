"""Blood pressure: derivation (METHOD ``bp-v3``) and reads (series, day).

Derivation rules (wellbeing.md §4.4 with the §3 defaults):

* Pairing: systolic and diastolic come from the **same source record**, exactly one of
  each, with the same instant, device, source and ingest source, and 0 < diastolic <
  systolic. Readings without an instant are excluded (counted).
* Pairing by time, only for Apple Health samples: there the two values are separate samples
  without a link. Same source app, device, start and end, exactly one of each, and
  0 < diastolic < systolic; flagged ``paired_by_time``, never with a pulse. Two readings at
  the same instant stay unpaired (counted) rather than guessed.
* Units: confirmed ``mmHg`` → basis ``source``; unverified → ``default`` (mmHg assumed);
  a confirmed other unit is excluded. Same for the optional pulse (bpm), taken from the
  same record and instant when exactly one of ``ecg.mean_heart_rate``,
  ``heart_rate.resting``, ``heart_rate.dynamic`` exists.
* Day: local date under the systolic offset (home time zone when missing,
  ``offset_assumed``).
* Keys: ``source_key`` from (ingest source, device, source); ``pair_key`` = sha256 of the
  record hash and both semantic keys, so it is stable across rebuilds (the legacy key
  used database ids).
* Categories are computed at read time (reference.py), never stored.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal

from . import reference, series
from .common import digest, place, source_key, unit_basis
from .refresh import INPUT_FILTER, Derived, MetricSpec

COMPONENTS = ("blood_pressure.systolic", "blood_pressure.diastolic")
PULSE_METRICS = ("ecg.mean_heart_rate", "heart_rate.resting", "heart_rate.dynamic")
SYNC = "apple_health_sync"
PAGE_MAX = 100
CITATIONS_MAX = 20


def _pairs_by_time(rows: list[dict], used: set[int]) -> list[tuple[dict, dict]]:
    """(systolic, diastolic) of the synced samples not paired by record."""
    groups: dict[tuple, dict[int, dict]] = defaultdict(dict)
    for row in rows:
        if row["metric"] in COMPONENTS and row["ingest_source"] == SYNC and row["id"] not in used \
                and row.get("device_code") and row.get("source_code") and row.get("start_at") is not None:
            groups[(row["source_code"], row["device_code"], row["start_at"], row.get("end_at"))][row["id"]] = row
    pairs = []
    for items in groups.values():
        systolic, diastolic = ([r for r in items.values() if r["metric"] == metric] for metric in COMPONENTS)
        if len(systolic) == len(diastolic) == 1 and 0 < diastolic[0]["value_num"] < systolic[0]["value_num"]:
            pairs.append((systolic[0], diastolic[0]))
    return pairs


def _bases(s: dict, d: dict) -> list[str] | None:
    bases = [unit_basis(r.get("unit"), r.get("unit_status"), "mmHg") for r in (s, d)]
    return None if None in bases else bases


def derive(rows: list[dict], home_zone: str, start: date, end: date) -> Derived:
    """``rows``: observations joined to their records (``record_id``, ``record_hash``,
    ``type_code``)."""
    records: dict[int, dict[int, dict]] = defaultdict(dict)
    for row in rows:
        records[row["record_id"]][row["id"]] = row
    component_ids = {row["id"] for row in rows if row["metric"] in COMPONENTS}
    result = Derived(inputs=len(component_ids))
    used: set[int] = set()
    pairs: dict[tuple[int, int], dict] = {}
    for record_id in sorted(records):
        items = records[record_id]
        parts = [[r for r in items.values() if r["metric"] == metric] for metric in COMPONENTS]
        if any(len(part) != 1 for part in parts):
            continue
        s, d = parts[0][0], parts[1][0]
        if (s["id"], d["id"]) in pairs:
            pairs[(s["id"], d["id"])]["types"].add(s["type_code"])
            continue
        if any(s.get(k) != d.get(k) for k in ("start_at", "device_code", "source_code", "ingest_source")):
            continue
        if not s.get("device_code") or not s.get("source_code") or s.get("start_at") is None:
            continue
        if not 0 < d["value_num"] < s["value_num"]:
            continue
        bases = _bases(s, d)
        if bases is None:
            continue
        placement = place(s["start_at"], s.get("timezone_name"), home_zone)
        pulses = [r for r in items.values() if r["metric"] in PULSE_METRICS and r.get("start_at") == s["start_at"]
                  and r.get("value_num") is not None and r["value_num"] > 0
                  and unit_basis(r.get("unit"), r.get("unit_status"), "bpm") is not None]
        pulse = pulses[0] if len(pulses) == 1 else None
        used.update((s["id"], d["id"]))
        if not start <= placement.day <= end:
            continue
        pairs[(s["id"], d["id"])] = {"s": s, "d": d, "bases": bases, "pulse": pulse, "placement": placement,
                                     "record_hash": s["record_hash"], "types": {s["type_code"]}, "flags": []}
    for s, d in _pairs_by_time(rows, used):
        bases = _bases(s, d)
        if bases is None:
            continue
        used.update((s["id"], d["id"]))
        placement = place(s["start_at"], s.get("timezone_name"), home_zone)
        if start <= placement.day <= end:
            pairs[(s["id"], d["id"])] = {
                "s": s, "d": d, "bases": bases, "pulse": None, "placement": placement,
                "record_hash": [s["record_hash"], d["record_hash"]], "types": {s["type_code"], d["type_code"]},
                "flags": ["paired_by_time"]}
    result.excluded["unpaired_or_invalid"] = len(component_ids - used) if component_ids - used else 0
    if not result.excluded["unpaired_or_invalid"]:
        del result.excluded["unpaired_or_invalid"]
    for (s_id, d_id), pair in sorted(pairs.items()):
        s, d, pulse, placement = pair["s"], pair["d"], pair["pulse"], pair["placement"]
        ingest = s.get("ingest_source") or "huawei_health_export"
        result.rows.append({
            "day": placement.day,
            "source_key": source_key("blood_pressure", ingest_source=ingest, device_code=s["device_code"],
                                     source_code=s["source_code"]),
            "pair_key": digest({"record": pair["record_hash"], "systolic": s["semantic_key"],
                                "diastolic": d["semantic_key"]}),
            "measured_at": s["start_at"], "utc_offset_minutes": placement.offset_minutes,
            "offset_assumed": placement.assumed, "device_code": s["device_code"], "source_code": s["source_code"],
            "ingest_source": ingest, "source_type": ",".join(sorted(pair["types"]))[:500],
            "systolic": s["value_num"], "diastolic": d["value_num"], "systolic_id": s_id, "diastolic_id": d_id,
            "systolic_raw_unit": s.get("raw_unit"), "diastolic_raw_unit": d.get("raw_unit"),
            "systolic_basis": pair["bases"][0], "diastolic_basis": pair["bases"][1],
            "systolic_origin": s["origin"], "diastolic_origin": d["origin"],
            "pulse_id": pulse["id"] if pulse else None, "pulse_metric": pulse["metric"] if pulse else None,
            "pulse_value": pulse["value_num"] if pulse else None, "pulse_unit": "bpm" if pulse else None,
            "pulse_raw_unit": pulse.get("raw_unit") if pulse else None,
            "pulse_basis": unit_basis(pulse.get("unit"), pulse.get("unit_status"), "bpm") if pulse else None,
            "flags": (["offset_assumed"] if placement.assumed else []) + pair["flags"]})
    return result


def load(conn, subject: str, window) -> list[dict]:
    """Components in the window, plus every component and pulse of their records."""
    params = window.params(subject, COMPONENTS)
    return conn.execute(
        f"""WITH components AS (
                SELECT o.id FROM health.observations o
                 WHERE {INPUT_FILTER} AND o.qualifier = '=' AND o.value_num IS NOT NULL),
            records AS (
                SELECT DISTINCT os.record_id FROM health.observation_sources os
                  JOIN components c ON c.id = os.observation_id)
            SELECT o.id, o.metric, o.value_num, o.unit, o.raw_unit, o.unit_status, o.origin, o.start_at, o.end_at,
                   o.timezone_name, o.collection_date, o.device_code, o.source_code, o.ingest_source, o.semantic_key,
                   sr.id AS record_id, sr.record_hash, sr.type_code
              FROM records r
              JOIN health.source_records sr ON sr.id = r.record_id AND sr.subject_key = %(subject)s
              JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
              JOIN health.observation_sources os ON os.record_id = sr.id
              JOIN health.observations o ON o.id = os.observation_id AND o.subject_key = sr.subject_key
             WHERE sf.evidence_domain = 'wellbeing' AND o.evidence_domain = 'wellbeing'
               AND o.metric = ANY(%(all_metrics)s) AND o.qualifier = '=' AND o.value_num IS NOT NULL
               AND o.is_preferred AND o.quality_status = 'valid'
             ORDER BY sr.id, o.id""",
        {**params, "all_metrics": list(COMPONENTS + PULSE_METRICS)}).fetchall()


_COLUMNS = ("day", "source_key", "pair_key", "measured_at", "utc_offset_minutes", "offset_assumed", "device_code",
            "source_code", "ingest_source", "source_type", "systolic", "diastolic", "systolic_id", "diastolic_id",
            "systolic_raw_unit", "diastolic_raw_unit", "systolic_basis", "diastolic_basis", "systolic_origin",
            "diastolic_origin", "pulse_id", "pulse_metric", "pulse_value", "pulse_unit", "pulse_raw_unit",
            "pulse_basis", "flags")


def write(conn, subject: str, method: str, derived: Derived) -> int:
    placeholders = ", ".join(["%s"] * (len(_COLUMNS) + 2))
    with conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO wellbeing.bp_measurements (subject_key, method_version, {', '.join(_COLUMNS)}) "
            f"VALUES ({placeholders})",
            [(subject, method, *(row[c] for c in _COLUMNS)) for row in derived.rows])
    return len(derived.rows)


SPEC = MetricSpec(name="blood_pressure", lock="bp_refresh", tables=("wellbeing.bp_measurements",),
                  input_metrics=COMPONENTS, margin_days=1, batch_cap=20000,
                  load=load, derive=derive, write=write)


# ---- Reads ----------------------------------------------------------------------------------

# Buckets: the latest reading of the bucket, plus count, extremes and means.
SERIES = series.SeriesTable(
    name="blood_pressure", table="wellbeing.bp_measurements",
    weight="count(*) DESC",
    aggregates="""(array_agg(t.systolic ORDER BY t.measured_at DESC, t.pair_key))[1] AS systolic,
                  (array_agg(t.diastolic ORDER BY t.measured_at DESC, t.pair_key))[1] AS diastolic,
                  (array_agg(t.day ORDER BY t.measured_at DESC, t.pair_key))[1] AS latest_day,
                  max(t.measured_at) AS measured_at, count(*) AS sample_count,
                  min(t.systolic) AS systolic_min, max(t.systolic) AS systolic_max,
                  min(t.diastolic) AS diastolic_min, max(t.diastolic) AS diastolic_max,
                  round(avg(t.systolic), 1) AS systolic_mean, round(avg(t.diastolic), 1) AS diastolic_mean,
                  'mmHg' AS unit""",
    device_columns="device_code, source_code, ingest_source")


def birth_date(conn, subject: str):
    row = conn.execute("SELECT birth_date FROM profile.entries WHERE subject_key = %s AND kind = 'birth_date' "
                       "ORDER BY revision DESC LIMIT 1", (subject,)).fetchone()
    return row["birth_date"] if row else None


def classified(row: dict | None, birth) -> dict | None:
    if row is None:
        return None
    day = row.get("day") or row.get("latest_day")
    if row.get("systolic") is None or day is None:
        return {**row, "category": None, "low": None, "unavailable": "no_reading"}
    return {**row, **reference.classify_bp(row["systolic"], row["diastolic"], birth, day)}


def read_series(conn, subject: str, start: date, end: date, resolution: str, source: str | None) -> dict:
    """Series plus the reference (thresholds and bands from one table), the per-bucket
    category of the latest reading and the extent (min diastolic, max systolic)."""
    result = series.read_series(conn, SERIES, subject, start, end, resolution, source)
    birth = birth_date(conn, subject)
    buckets = result["buckets"] = [classified(row, birth) for row in result["buckets"]]
    result["extent"] = None if not buckets else {
        "minimum": str(min(Decimal(row["diastolic_min"]) for row in buckets)),
        "maximum": str(max(Decimal(row["systolic_max"]) for row in buckets))}
    result["reference"] = reference.bp_reference()
    result["adult_reference_enabled"] = any(row["category"] is not None for row in buckets)
    return result


def day_detail(conn, subject: str, day: date, source: str | None, after: str | None = None,
               limit: int = PAGE_MAX) -> dict:
    """All readings of one day (paged by pair key), each classified; the current reading
    (latest over all history of the series), the four all-history extremes and citations."""
    series.begin_read(conn)
    source = series.resolve_day_source(conn, SERIES, subject, day, source)
    result = {"day": day, "source_key": source, "count": 0, "measurements": [], "next_pair": None,
              "current": None, "extrema": [], "citations": [], "citations_truncated": False,
              "reference": reference.bp_reference()}
    if source is None:
        return result
    birth = birth_date(conn, subject)
    rows = conn.execute(
        """SELECT * FROM wellbeing.bp_measurements WHERE subject_key = %s AND day = %s AND source_key = %s
              AND (%s::text IS NULL OR pair_key > %s) ORDER BY pair_key LIMIT %s""",
        (subject, day, source, after, after, limit + 1)).fetchall()
    count = conn.execute("SELECT count(*) AS n FROM wellbeing.bp_measurements WHERE subject_key = %s AND day = %s "
                         "AND source_key = %s", (subject, day, source)).fetchone()["n"]
    if not count:
        return result
    current = conn.execute(
        """SELECT * FROM wellbeing.bp_measurements WHERE subject_key = %s AND source_key = %s
            ORDER BY measured_at DESC, pair_key LIMIT 1""", (subject, source)).fetchone()
    extrema = []
    for component in ("systolic", "diastolic"):
        for direction, label in (("ASC", "Minimum"), ("DESC", "Maximum")):
            row = conn.execute(
                f"""SELECT * FROM wellbeing.bp_measurements WHERE subject_key = %s AND source_key = %s
                     ORDER BY {component} {direction}, measured_at DESC, pair_key LIMIT 1""",
                (subject, source)).fetchone()
            entry = classified(row, birth)
            entry["extreme"] = f"{label} {component}"
            entry["difference_from_current"] = row[component] - current[component]
            extrema.append(entry)
    citations = []
    if after is None:
        citations = conn.execute(
            """SELECT DISTINCT sf.path, sf.sha256, sr.record_key, sr.type_code
                 FROM wellbeing.bp_measurements b
                 JOIN health.observation_sources os ON os.observation_id = b.systolic_id
                  AND os.subject_key = b.subject_key
                 JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                 JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                WHERE b.subject_key = %s AND b.day = %s AND b.source_key = %s AND sf.evidence_domain = 'wellbeing'
                ORDER BY sf.path, sr.record_key, sf.sha256, sr.type_code LIMIT %s""",
            (subject, day, source, CITATIONS_MAX + 1)).fetchall()
    return series.exact({**result, "count": count, "measurements": [classified(r, birth) for r in rows[:limit]],
                         "next_pair": rows[limit - 1]["pair_key"] if len(rows) > limit else None,
                         "current": classified(current, birth), "extrema": extrema,
                         "citations": citations[:CITATIONS_MAX], "citations_truncated": len(citations) > CITATIONS_MAX})


def latest(conn, subject: str) -> dict | None:
    row = conn.execute(
        """SELECT day, source_key, measured_at, systolic, diastolic, unit, pulse_value, ingest_source, device_code,
                  flags FROM wellbeing.bp_measurements WHERE subject_key = %s
            ORDER BY measured_at DESC, source_key, pair_key LIMIT 1""", (subject,)).fetchone()
    if row is None:
        return None
    category = reference.classify_bp(row["systolic"], row["diastolic"], birth_date(conn, subject), row["day"])
    return series.exact({"systolic": row["systolic"], "diastolic": row["diastolic"], "unit": row["unit"],
                         "pulse": row["pulse_value"], "date": row["day"], "measured_at": row["measured_at"],
                         "source_key": row["source_key"], "source": row["ingest_source"],
                         "device_code": row["device_code"], "flags": row["flags"], **category,
                         "policy": reference.BP_POLICY, "domain": "wellbeing"})
