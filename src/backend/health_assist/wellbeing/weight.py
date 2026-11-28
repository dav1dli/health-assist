"""Body weight: derivation (METHOD ``weight-v5``) and reads (series, day with BMI).

Derivation rules (wellbeing.md §4.3 with the §3 defaults):

* Inputs: preferred, valid wellbeing ``body_weight`` observations with qualifier ``=``,
  from any ingest source, including manual entries (``manual_entry``: their own series).
* Body weight is always kg: a confirmed ``kg`` unit gives ``unit_basis='source'``, an
  unverified unit ``'default'``; a confirmed other unit is excluded (no conversion).
  Values ≤ 0 and rows without device or source are excluded.
* Day: local date of the instant under its offset (home time zone when missing,
  ``offset_assumed``); day-precision rows (manual entries) use their date, and their
  instant for ordering is the entry time (``source_files.imported_at``).
* Series = (ingest source, device, source); key from ``common.source_key``.
* Per day and series the latest sample wins; several different values at that latest
  instant give their mean (flag ``tie_averaged``, no single observation). All samples are
  kept in ``weight_samples``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from . import reference, series
from .common import mean, place, source_key, unit_basis
from .refresh import INPUT_FILTER, Derived, MetricSpec

SAMPLES_MAX = 100
CITATIONS_MAX = 20


def derive(rows: list[dict], home_zone: str, start: date, end: date) -> Derived:
    result = Derived(inputs=len(rows))
    groups: dict[tuple, list] = defaultdict(list)
    for row in rows:
        if not row.get("device_code") or not row.get("source_code"):
            result.excluded["missing_device_or_source"] += 1
            continue
        basis = unit_basis(row.get("unit"), row.get("unit_status"), "kg")
        if basis is None:
            result.excluded["unit_not_kg"] += 1
            continue
        if row.get("value_num") is None or row["value_num"] <= 0:
            result.excluded["invalid_value"] += 1
            continue
        if row.get("start_at") is not None:
            placement = place(row["start_at"], row.get("timezone_name"), home_zone)
            day, assumed, instant = placement.day, placement.assumed, row["start_at"]
        elif row.get("collection_date") is not None and row.get("entered_at") is not None:
            day, assumed, instant = row["collection_date"], False, row["entered_at"]
        else:
            result.excluded["no_time"] += 1
            continue
        if not start <= day <= end:
            continue
        ingest = row.get("ingest_source") or "huawei_health_export"
        key = source_key("body_weight", ingest_source=ingest, device_code=row["device_code"],
                         source_code=row["source_code"])
        groups[(day, key)].append({**row, "basis": basis, "assumed": assumed, "instant": instant,
                                   "ingest": ingest})
    for (day, key), samples in sorted(groups.items()):
        latest_time = max(s["instant"] for s in samples)
        latest = sorted((s for s in samples if s["instant"] == latest_time), key=lambda s: s["id"])
        values = {s["value_num"] for s in latest}
        flags = []
        if len(values) > 1:
            value, observation_id = mean([s["value_num"] for s in latest]), None
            basis = "default" if any(s["basis"] == "default" for s in latest) else "source"
            flags.append("tie_averaged")
        else:
            value, observation_id, basis = latest[0]["value_num"], latest[0]["id"], latest[0]["basis"]
        if any(s["assumed"] for s in latest):
            flags.append("offset_assumed")
        types = sorted({t for s in samples for t in (s.get("source_type") or "").split(",") if t})
        result.rows.append({
            "day": day, "source_key": key, "device_code": samples[0]["device_code"],
            "source_code": samples[0]["source_code"], "ingest_source": samples[0]["ingest"],
            "source_type": ",".join(types)[:500] or None, "raw_unit": latest[0].get("raw_unit"), "unit": "kg",
            "unit_basis": basis, "value_num": value, "observation_id": observation_id, "sample_count": len(samples),
            "flags": flags,
            "samples": [{"observation_id": s["id"], "measured_at": s["instant"], "value_num": s["value_num"]}
                        for s in samples]})
    return result


def load(conn, subject: str, window) -> list[dict]:
    return conn.execute(
        f"""SELECT o.id, o.value_num, o.unit, o.raw_unit, o.unit_status, o.start_at, o.timezone_name,
                   o.collection_date, o.device_code, o.source_code, o.ingest_source, r.source_type, r.entered_at
              FROM health.observations o
              LEFT JOIN LATERAL (
                  SELECT string_agg(DISTINCT sr.type_code, ',' ORDER BY sr.type_code) AS source_type,
                         min(sf.imported_at) AS entered_at
                    FROM health.observation_sources os
                    JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                    JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                   WHERE os.observation_id = o.id AND os.subject_key = o.subject_key) r ON TRUE
             WHERE {INPUT_FILTER} AND o.qualifier = '=' AND o.value_num IS NOT NULL
             ORDER BY o.id""", window.params(subject, SPEC.input_metrics)).fetchall()


def write(conn, subject: str, method: str, derived: Derived) -> int:
    with conn.cursor() as cur:
        for row in derived.rows:
            key = (subject, row["day"], row["source_key"], method)
            cur.execute(
                """INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code,
                       source_code, source_type, ingest_source, raw_unit, unit, unit_basis, value_num, observation_id,
                       sample_count, flags) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (*key, row["device_code"], row["source_code"], row["source_type"], row["ingest_source"],
                 row["raw_unit"], row["unit"], row["unit_basis"], row["value_num"], row["observation_id"],
                 row["sample_count"], row["flags"]))
            cur.executemany(
                """INSERT INTO wellbeing.weight_samples (subject_key, day, source_key, method_version, observation_id,
                       measured_at, value_num) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                [(*key, s["observation_id"], s["measured_at"], s["value_num"]) for s in row["samples"]])
    return len(derived.rows)


SPEC = MetricSpec(name="weight", lock="weight_refresh", tables=("wellbeing.weight_days",),
                  input_metrics=("body_weight",), margin_days=1, batch_cap=20000,
                  load=load, derive=derive, write=write)


# ---- Reads ----------------------------------------------------------------------------------

# Buckets show the latest recorded day of the bucket (not an average), plus min/max.
SERIES = series.SeriesTable(
    name="weight", table="wellbeing.weight_days",
    weight="sum(t.sample_count) DESC",
    aggregates="""(array_agg(t.value_num ORDER BY t.day DESC))[1] AS value_num,
                  (array_agg(t.day ORDER BY t.day DESC))[1] AS latest_day,
                  min(t.value_num) AS minimum, max(t.value_num) AS maximum, sum(t.sample_count) AS sample_count,
                  'kg' AS unit, bool_or(t.unit_basis = 'default') AS unit_defaulted""",
    device_columns="device_code, source_code, ingest_source")


def profile_facts(conn, subject: str, day: date) -> dict:
    """Height in effect on ``day`` (greatest effective_date ≤ day, newest revision) and the
    current birth date."""
    height = conn.execute(
        """SELECT height_cm, effective_date, revision FROM profile.entries
            WHERE subject_key = %s AND kind = 'height' AND effective_date <= %s
            ORDER BY effective_date DESC, revision DESC LIMIT 1""", (subject, day)).fetchone()
    birth = conn.execute(
        """SELECT birth_date FROM profile.entries WHERE subject_key = %s AND kind = 'birth_date'
            ORDER BY revision DESC LIMIT 1""", (subject,)).fetchone()
    return {"height": height, "birth_date": birth["birth_date"] if birth else None}


def bmi_facts(weight_kg, day: date, facts: dict) -> dict:
    """``{bmi, bmi_category, bmi_unavailable, bmi_reference, height}`` for one day's weight."""
    height = facts["height"]
    height_cm = height["height_cm"] if height else None
    value = reference.bmi(weight_kg, height_cm)
    unavailable = None
    if weight_kg is None:
        unavailable = "no_weight"
    elif value is None:
        unavailable = "height_required"
    category = reference.bmi_category(weight_kg, height_cm, facts["birth_date"], day) if value is not None else None
    if value is not None and category is None:
        unavailable = "category_needs_age_20" if facts["birth_date"] else "category_needs_birth_date"
    return {"bmi": value, "bmi_category": category, "bmi_unavailable": unavailable,
            "bmi_reference": reference.BMI_REFERENCE, "height": height}


def day_detail(conn, subject: str, day: date, source: str | None, after: int = 0, limit: int = SAMPLES_MAX) -> dict:
    """One day of one series (auto: the day's best source): summary, BMI from the height in
    effect that day and the adult category, change from the previous recorded day, samples
    (paged by observation id) and citations of the chosen sample."""
    series.begin_read(conn)
    source = series.resolve_day_source(conn, SERIES, subject, day, source)
    empty = {"day": day, "source_key": source, "summary": None, "bmi": None, "bmi_category": None,
             "bmi_unavailable": "no_weight", "bmi_reference": reference.BMI_REFERENCE, "height": None, "change": None,
             "samples": [], "next_sample": None, "citations": [], "citations_truncated": False}
    if source is None:
        return empty
    summary = conn.execute(
        """SELECT day, source_key, method_version, device_code, source_code, source_type, ingest_source, raw_unit, unit,
                  unit_basis, value_num, observation_id, sample_count, flags, refreshed_at
             FROM wellbeing.weight_days WHERE subject_key = %s AND day = %s AND source_key = %s
             ORDER BY method_version LIMIT 1""", (subject, day, source)).fetchone()
    if summary is None:
        return empty
    samples = conn.execute(
        """SELECT s.observation_id, s.measured_at, s.value_num, o.unit AS source_unit,
                  o.unit_status AS source_unit_status, o.origin
             FROM wellbeing.weight_samples s
             JOIN health.observations o ON o.id = s.observation_id AND o.subject_key = s.subject_key
            WHERE s.subject_key = %s AND s.day = %s AND s.source_key = %s AND s.observation_id > %s
            ORDER BY s.observation_id LIMIT %s""", (subject, day, source, after, limit + 1)).fetchall()
    previous = conn.execute(
        """SELECT day, value_num FROM wellbeing.weight_days WHERE subject_key = %s AND source_key = %s AND day < %s
            ORDER BY day DESC LIMIT 1""", (subject, source, day)).fetchone()
    citations = []
    if summary["observation_id"] is not None:
        citations = conn.execute(
            """SELECT DISTINCT sf.path, sf.sha256, sr.record_key, sr.type_code
                 FROM health.observation_sources os
                 JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                 JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                WHERE os.observation_id = %s AND os.subject_key = %s AND sf.evidence_domain = 'wellbeing'
                ORDER BY sf.path, sr.record_key, sr.type_code, sf.sha256 LIMIT %s""",
            (summary["observation_id"], subject, CITATIONS_MAX + 1)).fetchall()
    facts = bmi_facts(summary["value_num"], day, profile_facts(conn, subject, day))
    change = None
    if previous is not None:
        change = {"previous_day": previous["day"], "previous_value": previous["value_num"],
                  "difference": summary["value_num"] - previous["value_num"], "unit": "kg"}
    return exact_dict({**empty, "summary": summary, **facts, "change": change, "samples": samples[:limit],
                       "next_sample": samples[limit - 1]["observation_id"] if len(samples) > limit else None,
                       "citations": citations[:CITATIONS_MAX], "citations_truncated": len(citations) > CITATIONS_MAX})


def exact_dict(value: dict) -> dict:
    return series.exact(value)


def latest(conn, subject: str) -> dict | None:
    """The latest weight day across sources (ties: most samples, lowest key) with BMI."""
    row = conn.execute(
        """SELECT day, source_key, value_num, unit, unit_basis, ingest_source, device_code, source_code, flags
             FROM wellbeing.weight_days WHERE subject_key = %s
            ORDER BY day DESC, sample_count DESC, source_key LIMIT 1""", (subject,)).fetchone()
    if row is None:
        return None
    facts = bmi_facts(row["value_num"], row["day"], profile_facts(conn, subject, row["day"]))
    return series.exact({"value": row["value_num"], "unit": row["unit"], "unit_basis": row["unit_basis"],
                         "date": row["day"], "source_key": row["source_key"], "source": row["ingest_source"],
                         "device_code": row["device_code"], "flags": row["flags"], "bmi": facts["bmi"],
                         "bmi_category": facts["bmi_category"], "domain": "wellbeing"})
