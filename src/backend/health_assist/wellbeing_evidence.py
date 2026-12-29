"""Wellbeing (device) evidence reads for the agent tools (clinical.md §7.3, wellbeing.md).

The three agent tools ``wellbeing_coverage``, ``wellbeing_history`` and
``wellbeing_summary`` read device observations (``evidence_domain = 'wellbeing'``) of
one subject, never clinical ones, with raw units, device/source codes, quality and
citations kept. Values are decimal strings as stored.

Legacy defect fixed here: the legacy summary joined observations to their provenance
links before aggregating, so an observation with several source records was counted
(and averaged) once per link. Here every observation is counted once;
``source_file_count`` is counted separately over the links. As in the legacy summary,
only observations with provenance are summarized.

Dates: an observation's local date is its recorded collection date, else (synced samples have
an instant only) the day of its instant in the subject's home time zone, reported as
``local_date_assumed``. Date ranges use the same day.
"""

from __future__ import annotations

import psycopg

from .clinical import CITATIONS_MAX, _begin_read, _plain, check_limit, check_metric, date_range

HISTORY_LIMIT_MAX = 100
STATISTIC = "arithmetic_mean_of_recorded_samples_not_time_weighted"
INTERPRETATION = "wellbeing_device_or_app_evidence_not_clinical_measurement"

_GROUP = ("unit", "raw_unit", "unit_status", "quality_status", "origin", "device_code", "source_code")

_HOME_ZONE = "(SELECT s.home_timezone FROM health.subjects s WHERE s.subject_key = %(subject)s)"
_LOCAL_DATE = f"COALESCE(o.collection_date, (o.start_at AT TIME ZONE {_HOME_ZONE})::date)"


def _in_range(start, end) -> str:
    """SQL condition: the local date of ``o`` lies in the inclusive range. The instant is
    compared with the range's bounds, so both arms can use an index."""
    day, instant = [], []
    if start is not None:
        day.append("o.collection_date >= %(start)s::date")
        instant.append(f"o.start_at >= (%(start)s::date::timestamp AT TIME ZONE {_HOME_ZONE})")
    if end is not None:
        day.append("o.collection_date <= %(end)s::date")
        instant.append(f"o.start_at < ((%(end)s::date + 1)::timestamp AT TIME ZONE {_HOME_ZONE})")
    if not day:
        return "true"
    return f"(({' AND '.join(day)}) OR (o.collection_date IS NULL AND {' AND '.join(instant)}))"


# The metric's samples around the range: whole UTC days with a day's margin, as local dates
# differ from UTC dates by at most one; _in_range() then decides exactly.
_SAMPLES = """wellbeing.samples(%(subject)s, ARRAY[%(metric)s::text],
                       coalesce((%(start)s::date - 1)::timestamp AT TIME ZONE 'UTC', '-infinity'),
                       coalesce((%(end)s::date + 2)::timestamp AT TIME ZONE 'UTC', 'infinity'))"""


def coverage(conn: psycopg.Connection, subject_key: str) -> list[dict]:
    """Wellbeing observations grouped by metric, units, status, origin, quality, device and
    source: ``sample_count``, first/last local date (``local_date_assumed`` when any comes from
    the home time zone) and first/last UTC instant."""
    _begin_read(conn)
    return conn.execute(
        f"""SELECT metric, unit, raw_unit, unit_status, origin, quality_status, device_code, source_code,
                  count(*) AS sample_count, min({_LOCAL_DATE}) AS first_local_date,
                  max({_LOCAL_DATE}) AS last_local_date, bool_or(collection_date IS NULL) AS local_date_assumed,
                  min(start_at) AS first_utc, max(end_at) AS last_utc
             FROM wellbeing.samples(%(subject)s, NULL, '-infinity', 'infinity') o
            GROUP BY metric, unit, raw_unit, unit_status, origin, quality_status, device_code, source_code
            ORDER BY metric, device_code NULLS FIRST, source_code NULLS FIRST, unit NULLS FIRST, raw_unit NULLS FIRST,
                     unit_status, origin, quality_status""", {"subject": subject_key}).fetchall()


def history(conn: psycopg.Connection, subject_key: str, metric: str, start=None, end=None,
            limit: int = HISTORY_LIMIT_MAX) -> list[dict]:
    """Preferred wellbeing observations of one metric, newest first, each with its
    ``local_date`` (``local_date_assumed`` when it comes from the home time zone) and up to 20
    citations (path, sha256, record key, type, native id, record index, device, source)."""
    check_metric(metric)
    check_limit(limit, HISTORY_LIMIT_MAX)
    start, end = date_range(start, end)
    _begin_read(conn)
    rows = conn.execute(
        f"""SELECT o.*, {_LOCAL_DATE} AS local_date, o.collection_date IS NULL AS local_date_assumed
             FROM {_SAMPLES} o
            WHERE o.is_preferred AND {_in_range(start, end)}
            ORDER BY start_at DESC NULLS LAST, id DESC LIMIT %(limit)s""",
        {"subject": subject_key, "metric": metric, "start": start, "end": end, "limit": limit}).fetchall()
    citations: dict[int, list[dict]] = {}
    if rows:
        for row in conn.execute(
                """SELECT observation_id, path, sha256, record_key, type_code, native_id, record_index, device_code,
                          source_code FROM (
                       SELECT os.observation_id, sf.path, sf.sha256, sr.record_key, sr.type_code, sr.native_id,
                              sr.record_index, sr.device_code, sr.source_code,
                              row_number() OVER (PARTITION BY os.observation_id ORDER BY sf.path, sr.record_key) AS n
                         FROM health.observation_sources os
                         JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                         JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                        WHERE os.observation_id = ANY(%s) AND os.subject_key = %s) cited
                    WHERE n <= %s ORDER BY observation_id, path, record_key""",
                ([row["id"] for row in rows], subject_key, CITATIONS_MAX)).fetchall():
            citations.setdefault(row.pop("observation_id"), []).append(row)
    return [{**_plain(row), "citations": citations.get(row["id"], [])} for row in rows]


def summary(conn: psycopg.Connection, subject_key: str, metric: str, start=None, end=None) -> list[dict]:
    """Per unit, raw unit, status, quality, origin, device and source: ``sample_count`` (each
    observation once), ``source_file_count``, first/last local date and UTC instant,
    ``local_date_assumed``, ``minimum``, ``maximum`` and ``arithmetic_sample_mean`` (decimal
    strings), with the statistic and interpretation labels."""
    check_metric(metric)
    start, end = date_range(start, end)
    _begin_read(conn)
    group = ", ".join(_GROUP)
    obs_group = ", ".join(f"obs.{c}" for c in _GROUP)
    same_group = " AND ".join(f"a.{c} IS NOT DISTINCT FROM f.{c}" for c in _GROUP)
    rows = conn.execute(
        f"""WITH obs AS (
                SELECT o.id, o.value_num, o.collection_date, {_LOCAL_DATE} AS local_date, o.start_at, o.end_at,
                       {", ".join("o." + c for c in _GROUP)}
                  FROM {_SAMPLES} o
                 WHERE o.is_preferred
                   AND {_in_range(start, end)}
                   AND EXISTS (SELECT 1 FROM health.observation_sources os
                                WHERE os.observation_id = o.id AND os.subject_key = o.subject_key)
            ), files AS (
                SELECT {obs_group}, count(DISTINCT sr.source_file_id) AS source_file_count
                  FROM obs
                  JOIN health.observation_sources os ON os.observation_id = obs.id
                  JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                 GROUP BY {obs_group}
            ), aggregated AS (
                SELECT {group}, count(*) AS sample_count,
                       min(local_date) AS first_local_date, max(local_date) AS last_local_date,
                       bool_or(collection_date IS NULL) AS local_date_assumed,
                       min(start_at) AS first_utc, max(end_at) AS last_utc,
                       min(value_num) AS minimum, max(value_num) AS maximum, avg(value_num) AS arithmetic_sample_mean
                  FROM obs GROUP BY {group}
            )
            SELECT a.unit, a.raw_unit, a.unit_status, a.quality_status, a.origin, a.device_code, a.source_code,
                   a.sample_count, COALESCE(f.source_file_count, 0) AS source_file_count,
                   a.first_local_date, a.last_local_date, a.local_date_assumed, a.first_utc, a.last_utc,
                   a.minimum, a.maximum, a.arithmetic_sample_mean
              FROM aggregated a LEFT JOIN files f ON {same_group}
             ORDER BY a.device_code NULLS FIRST, a.source_code NULLS FIRST, a.unit NULLS FIRST, a.quality_status,
                      a.raw_unit NULLS FIRST, a.unit_status, a.origin""",
        {"subject": subject_key, "metric": metric, "start": start, "end": end}).fetchall()
    return [{**_plain(row), "statistic": STATISTIC, "interpretation": INTERPRETATION} for row in rows]
