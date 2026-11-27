"""Heart rate: derivation (METHOD ``heart-rate-v2``) and reads; the sample aggregation is
shared with SpO2 (spo2.py).

Derivation rules (wellbeing.md §3.4 with the §7 defaults):

* ``heart_rate.dynamic`` samples: preferred, valid wellbeing observations with an instant,
  qualifier ``=``, value > 0. Unit: confirmed ``bpm`` → ``source``; unverified →
  ``default``; a confirmed other unit is excluded. Rows without device or source are
  excluded.
* Day: local date under the sample's offset (home time zone when missing,
  ``offset_assumed``). Series = (ingest source, device, source, raw unit).
* Samples at the same instant: identical values collapse to one (lowest id); different
  values → the later-recorded sample (highest id) is used and the day is flagged
  ``tie_resolved``. Each instant counts once.
* Day: min, max, sum and count (mean = sum/count at read time, an unweighted sample mean),
  ``excluded_count`` = samples of that day not used.
* ``heart_rate.resting``: per day and series the latest value (by instant, day-precision
  rows by id) → ``resting_heart_rate_days``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from . import series
from .common import place, source_key, unit_basis
from .refresh import INPUT_FILTER, Derived, MetricSpec

DYNAMIC = "heart_rate.dynamic"
RESTING = "heart_rate.resting"
SAMPLES_MAX = 2000


def derive_samples(rows: list[dict], home_zone: str, start: date, end: date, *, key_metric: str, unit: str,
                   maximum=None, result: Derived | None = None) -> Derived:
    """Daily aggregates of instant samples (heart rate, SpO2). ``maximum``: values above it
    are excluded (SpO2 ≤ 100)."""
    result = result or Derived()
    result.inputs += len(rows)
    groups: dict[tuple, dict] = defaultdict(lambda: defaultdict(list))
    identity: dict[tuple, dict] = {}
    for row in rows:
        if not row.get("device_code") or not row.get("source_code"):
            result.excluded["missing_device_or_source"] += 1
            continue
        if row.get("start_at") is None:
            result.excluded["no_instant"] += 1
            continue
        basis = unit_basis(row.get("unit"), row.get("unit_status"), unit)
        if basis is None:
            result.excluded[f"unit_not_{unit}"] += 1
            continue
        value = row.get("value_num")
        if value is None or value <= 0 or (maximum is not None and value > maximum):
            result.excluded["invalid_value"] += 1
            continue
        placement = place(row["start_at"], row.get("timezone_name"), home_zone)
        if not start <= placement.day <= end:
            continue
        ingest = row.get("ingest_source") or "huawei_health_export"
        key = source_key(key_metric, ingest_source=ingest, device_code=row["device_code"],
                         source_code=row["source_code"], raw_unit=row.get("raw_unit"))
        identity[key] = {"device_code": row["device_code"], "source_code": row["source_code"],
                         "ingest_source": ingest, "raw_unit": row.get("raw_unit")}
        groups[(placement.day, key)][row["start_at"]].append({**row, "basis": basis, "placement": placement})
    for (day, key), instants in sorted(groups.items()):
        samples, excluded, tie = [], 0, False
        for instant, variants in sorted(instants.items()):
            variants.sort(key=lambda item: item["id"])
            if len({item["value_num"] for item in variants}) > 1:
                chosen, tie = variants[-1], True
            else:
                chosen = variants[0]
            excluded += len(variants) - 1
            samples.append(chosen)
        values = [s["value_num"] for s in samples]
        flags = []
        if tie:
            flags.append("tie_resolved")
        if any(s["placement"].assumed for s in samples):
            flags.append("offset_assumed")
        result.excluded["duplicate_instant"] += excluded
        result.rows.append({
            "kind": "samples", "day": day, "source_key": key, **identity[key],
            "unit": unit, "unit_basis": "default" if any(s["basis"] == "default" for s in samples) else "source",
            "minimum": min(values), "maximum": max(values), "value_sum": sum(values), "sample_count": len(samples),
            "excluded_count": excluded, "flags": flags,
            "samples": [{"measured_at": s["start_at"], "observation_id": s["id"], "value_num": s["value_num"],
                         "offset": s["placement"].offset_minutes, "assumed": s["placement"].assumed}
                        for s in samples]})
    if not result.excluded["duplicate_instant"]:
        del result.excluded["duplicate_instant"]
    return result


def derive_resting(rows: list[dict], home_zone: str, start: date, end: date, result: Derived) -> Derived:
    result.inputs += len(rows)
    groups: dict[tuple, list] = defaultdict(list)
    for row in rows:
        if not row.get("device_code") or not row.get("source_code"):
            result.excluded["missing_device_or_source"] += 1
            continue
        basis = unit_basis(row.get("unit"), row.get("unit_status"), "bpm")
        if basis is None:
            result.excluded["unit_not_bpm"] += 1
            continue
        if row.get("value_num") is None or row["value_num"] <= 0:
            result.excluded["invalid_value"] += 1
            continue
        if row.get("start_at") is not None:
            placement = place(row["start_at"], row.get("timezone_name"), home_zone)
            day = placement.day
        elif row.get("collection_date") is not None:
            placement, day = None, row["collection_date"]
        else:
            result.excluded["no_time"] += 1
            continue
        if not start <= day <= end:
            continue
        ingest = row.get("ingest_source") or "huawei_health_export"
        key = source_key(RESTING, ingest_source=ingest, device_code=row["device_code"],
                         source_code=row["source_code"], raw_unit=row.get("raw_unit"))
        groups[(day, key)].append({**row, "basis": basis, "placement": placement, "ingest": ingest})
    for (day, key), items in sorted(groups.items()):
        chosen = max(items, key=lambda item: (item["start_at"] is not None,
                                              item["start_at"].timestamp() if item["start_at"] else 0.0, item["id"]))
        placement = chosen["placement"]
        result.rows.append({
            "kind": "resting", "day": day, "source_key": key, "device_code": chosen["device_code"],
            "source_code": chosen["source_code"], "ingest_source": chosen["ingest"], "raw_unit": chosen.get("raw_unit"),
            "unit": "bpm", "unit_basis": chosen["basis"], "value_num": chosen["value_num"],
            "observation_id": chosen["id"], "measured_at": chosen["start_at"],
            "utc_offset_minutes": placement.offset_minutes if placement else None,
            "offset_assumed": placement.assumed if placement else False, "sample_count": len(items),
            "flags": ["offset_assumed"] if placement and placement.assumed else []})
    return result


def derive(rows: list[dict], home_zone: str, start: date, end: date) -> Derived:
    result = derive_samples([r for r in rows if r["metric"] == DYNAMIC], home_zone, start, end,
                            key_metric=DYNAMIC, unit="bpm")
    return derive_resting([r for r in rows if r["metric"] == RESTING], home_zone, start, end, result)


def load_samples(conn, subject: str, window, metrics) -> list[dict]:
    return conn.execute(
        f"""SELECT o.id, o.metric, o.value_num, o.unit, o.raw_unit, o.unit_status, o.start_at, o.timezone_name,
                   o.collection_date, o.device_code, o.source_code, o.ingest_source
              FROM health.observations o
             WHERE {INPUT_FILTER} AND o.qualifier = '=' AND o.value_num IS NOT NULL
             ORDER BY o.id""", window.params(subject, metrics)).fetchall()


def load(conn, subject: str, window) -> list[dict]:
    return load_samples(conn, subject, window, SPEC.input_metrics)


def write_samples(conn, subject: str, method: str, rows: list[dict], days_table: str, samples_table: str,
                  with_offsets: bool) -> int:
    with conn.cursor() as cur:
        for row in rows:
            key = (subject, row["day"], row["source_key"], method)
            extra = ", ingest_source" if days_table.endswith("spo2_days") else ""
            values = (row["ingest_source"],) if extra else ()
            cur.execute(
                f"""INSERT INTO {days_table} (subject_key, day, source_key, method_version, device_code, source_code,
                        raw_unit, unit, unit_basis, minimum, maximum, value_sum, sample_count, excluded_count,
                        flags{extra}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                        {', %s' if extra else ''})""",
                (*key, row["device_code"], row["source_code"], row["raw_unit"], row["unit"], row["unit_basis"],
                 row["minimum"], row["maximum"], row["value_sum"], row["sample_count"], row["excluded_count"],
                 row["flags"], *values))
            if with_offsets:
                cur.executemany(
                    f"""INSERT INTO {samples_table} (subject_key, day, source_key, method_version, measured_at,
                            observation_id, value_num, utc_offset_minutes, offset_assumed)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [(*key, s["measured_at"], s["observation_id"], s["value_num"], s["offset"], s["assumed"])
                     for s in row["samples"]])
            else:
                cur.executemany(
                    f"""INSERT INTO {samples_table} (subject_key, day, source_key, method_version, measured_at,
                            observation_id, value_num) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(*key, s["measured_at"], s["observation_id"], s["value_num"]) for s in row["samples"]])
    return len(rows)


def write(conn, subject: str, method: str, derived: Derived) -> int:
    written = write_samples(conn, subject, method, [r for r in derived.rows if r["kind"] == "samples"],
                            "wellbeing.heart_rate_days", "wellbeing.heart_rate_samples", with_offsets=False)
    resting = [r for r in derived.rows if r["kind"] == "resting"]
    columns = ("day", "source_key", "device_code", "source_code", "ingest_source", "raw_unit", "unit", "unit_basis",
               "value_num", "observation_id", "measured_at", "utc_offset_minutes", "offset_assumed", "sample_count",
               "flags")
    with conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO wellbeing.resting_heart_rate_days (subject_key, method_version, {', '.join(columns)}) "
            f"VALUES ({', '.join(['%s'] * (len(columns) + 2))})",
            [(subject, method, *(row[c] for c in columns)) for row in resting])
    return written + len(resting)


SPEC = MetricSpec(name="heart_rate", lock="heart_rate_refresh",
                  tables=("wellbeing.heart_rate_days", "wellbeing.resting_heart_rate_days"),
                  input_metrics=(DYNAMIC, RESTING), margin_days=1, batch_cap=60000,
                  load=load, derive=derive, write=write)


# ---- Reads ----------------------------------------------------------------------------------

def sample_series(name: str, table: str) -> series.SeriesTable:
    return series.SeriesTable(
        name=name, table=table, weight="sum(t.sample_count) DESC",
        aggregates="""min(t.minimum) AS minimum, max(t.maximum) AS maximum,
                      round(sum(t.value_sum) / sum(t.sample_count), 1) AS sample_mean,
                      sum(t.sample_count) AS sample_count, sum(t.excluded_count) AS excluded_count,
                      min(t.unit) AS unit, bool_or(t.unit_basis = 'default') AS unit_defaulted""")


SERIES = sample_series("heart_rate", "wellbeing.heart_rate_days")
RESTING_SERIES = series.SeriesTable(
    name="resting_heart_rate", table="wellbeing.resting_heart_rate_days", weight="sum(t.sample_count) DESC",
    aggregates="""round(avg(t.value_num), 1) AS mean, min(t.value_num) AS minimum, max(t.value_num) AS maximum,
                  (array_agg(t.value_num ORDER BY t.day DESC))[1] AS latest, count(*) AS observed_days,
                  'bpm' AS unit""",
    device_columns="device_code, source_code, ingest_source")


def read_series(conn, subject: str, start: date, end: date, resolution: str, source: str | None) -> dict:
    """Dynamic heart-rate series plus the resting heart rate of the same range (auto source)."""
    result = series.read_series(conn, SERIES, subject, start, end, resolution, source)
    resting = series.read_series(conn, RESTING_SERIES, subject, start, end, resolution, None)
    result["unit"] = "bpm"
    result["statistic"] = "sample_mean_not_time_weighted"
    result["resting"] = {key: resting[key] for key in ("sources", "selected_source", "buckets")}
    return result


def day_samples(conn, subject: str, day: date, source: str | None, table: series.SeriesTable, samples_table: str,
                offsets: bool) -> dict:
    series.begin_read(conn)
    source = series.resolve_day_source(conn, table, subject, day, source)
    result = {"day": day, "source_key": source, "summary": None, "samples": [], "truncated": False}
    if source is None:
        return result
    summary = conn.execute(
        f"""SELECT day, source_key, method_version, device_code, source_code, raw_unit, unit, unit_basis, minimum,
                   maximum, round(value_sum / sample_count, 1) AS sample_mean, sample_count, excluded_count, flags,
                   refreshed_at FROM {table.table} WHERE subject_key = %s AND day = %s AND source_key = %s
             ORDER BY method_version LIMIT 1""", (subject, day, source)).fetchone()
    columns = "measured_at, value_num" + (", utc_offset_minutes, offset_assumed" if offsets else "")
    rows = conn.execute(
        f"""SELECT {columns} FROM {samples_table} WHERE subject_key = %s AND day = %s AND source_key = %s
             ORDER BY measured_at LIMIT %s""", (subject, day, source, SAMPLES_MAX + 1)).fetchall()
    return series.exact({**result, "summary": summary, "samples": rows[:SAMPLES_MAX],
                         "truncated": len(rows) > SAMPLES_MAX})


def day_detail(conn, subject: str, day: date, source: str | None) -> dict:
    result = day_samples(conn, subject, day, source, SERIES, "wellbeing.heart_rate_samples", offsets=False)
    resting = conn.execute(
        """SELECT day, source_key, value_num, unit, unit_basis, measured_at, observation_id, flags
             FROM wellbeing.resting_heart_rate_days WHERE subject_key = %s AND day = %s
            ORDER BY sample_count DESC, source_key LIMIT 1""", (subject, day)).fetchone()
    result["resting"] = series.exact(resting)
    return result


def latest_resting(conn, subject: str) -> dict | None:
    row = conn.execute(
        """SELECT day, source_key, value_num, unit, unit_basis, ingest_source, device_code, flags
             FROM wellbeing.resting_heart_rate_days WHERE subject_key = %s
            ORDER BY day DESC, sample_count DESC, source_key LIMIT 1""", (subject,)).fetchone()
    if row is None:
        return None
    return series.exact({"value": row["value_num"], "unit": row["unit"], "date": row["day"],
                         "source_key": row["source_key"], "source": row["ingest_source"],
                         "device_code": row["device_code"], "flags": row["flags"], "domain": "wellbeing"})
