"""Sleep: derivation (METHOD ``sleep-v5``) and reads.

Derivation rules (wellbeing.md §3.1 with the §7 defaults):

* Inputs: preferred, valid wellbeing ``sleep.session`` (value ``recorded_sleep_session``)
  and ``sleep.stage`` observations with unit ``interval``, any ingest source. Series =
  (ingest source, device, source); rows without device or source are excluded.
* Stage labels: DEEP→deep, SHALLOW→light, DREAM→``dream`` (the source label, **not**
  REM), WAKE→awake, NOON→``nap`` (a label, never asleep), anything else→unknown.
* Sessions sharing (start, offset) are merged (end = latest end; extra ends are
  ``boundary_variant_count``). Sessions longer than 24 h or with end ≤ start are excluded.
  A missing or invalid offset uses the home time zone (``offset_assumed``).
* Overlapping sessions: the session with the most asleep time is kept (ties: longer
  session, then earlier start) and the sessions it overlaps are dropped; counted in
  ``conflict_count``, flag ``overlap_resolved`` on the kept night.
* Day = local date of the session end (wake day).
* Stages attach to the session that fully contains them; exact duplicates merge. On
  overlapping stages the later-recorded stage (higher observation id) wins the overlap;
  the earlier one is cut (flag ``overlap_resolved`` on the pieces and the day).
* Day totals over all kept sessions: ``sleep_ms`` = deep+light+dream (NULL without an
  asleep stage), awake/nap/unknown (recorded as their own values, not as ``partial``).
* ``partial`` (sleep-v5) is set only when inputs of that night were discarded (a session
  dropped or stages cut by an overlap, a stage with an invalid interval starting inside a
  kept session, a stage overlapping a kept session without being contained in it) or when
  more than 15 minutes of the main session are not covered by stages. It is a hint and
  never hides data; ``awakening_count`` (asleep→awake→asleep per session) is always computed.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from . import series
from .common import local_day, parse_offset, source_key, zone_offset_minutes
from .refresh import INPUT_FILTER, Derived, MetricSpec

STAGES = {
    "PROFESSIONAL_SLEEP_DEEP": "deep",
    "PROFESSIONAL_SLEEP_SHALLOW": "light",
    "PROFESSIONAL_SLEEP_DREAM": "dream",
    "PROFESSIONAL_SLEEP_WAKE": "awake",
    "PROFESSIONAL_SLEEP_NOON": "nap",
}
ASLEEP = frozenset({"deep", "light", "dream"})
MAX_SESSION = timedelta(hours=24)
UNCOVERED_PARTIAL_MS = 15 * 60 * 1000
SESSION_VALUE = "recorded_sleep_session"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def stage_label(value) -> str:
    return STAGES.get(value, "unknown")


def ms(start: datetime, end: datetime) -> int:
    delta = end - start
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _series(row):
    if not row.get("device_code") or not row.get("source_code"):
        return None
    return row.get("ingest_source") or "huawei_health_export", row["device_code"], row["source_code"]


def _valid(row) -> bool:
    return row.get("start_at") is not None and row.get("end_at") is not None and row["start_at"] < row["end_at"]


def _offset(row, home_zone) -> tuple[int, bool]:
    minutes = parse_offset(row.get("timezone_name"))
    if minutes is not None:
        return minutes, False
    return zone_offset_minutes(home_zone, row["end_at"]), True


def paint(stages: list[dict]) -> tuple[list[dict], int]:
    """Resolve overlapping stages: later-recorded (higher ``order``) wins the overlap.
    Returns non-overlapping pieces and the number of overlaps resolved."""
    pieces: list[dict] = []
    resolved = 0
    for stage in sorted(stages, key=lambda item: item["order"]):
        kept, overlapped = [], False
        for piece in pieces:
            if piece["end_at"] <= stage["start_at"] or piece["start_at"] >= stage["end_at"]:
                kept.append(piece)
                continue
            overlapped = True
            if piece["start_at"] < stage["start_at"]:
                kept.append({**piece, "end_at": stage["start_at"], "overlap_resolved": True})
            if piece["end_at"] > stage["end_at"]:
                kept.append({**piece, "start_at": stage["end_at"], "overlap_resolved": True})
        resolved += overlapped
        kept.append({**stage, "overlap_resolved": overlapped or stage.get("overlap_resolved", False)})
        pieces = kept
    pieces.sort(key=lambda item: (item["start_at"], item["end_at"]))
    return pieces, resolved


def interruptions(intervals: list[dict]) -> int:
    count, asleep, pending = 0, False, False
    for interval in intervals:
        if interval["stage"] == "awake":
            pending = pending or asleep
            asleep = False
        elif interval["stage"] in ASLEEP:
            count += int(pending)
            pending, asleep = False, True
    return count


def derive(rows: list[dict], home_zone: str, start: date, end: date) -> Derived:
    """Day rows for wake days in [start, end] from session and stage observations."""
    result = Derived(inputs=len(rows))
    sessions_by_series: dict[tuple, dict] = defaultdict(dict)
    stages_by_series: dict[tuple, list] = defaultdict(list)
    invalid_by_series: dict[tuple, list] = defaultdict(list)
    for row in rows:
        key = _series(row)
        if key is None:
            result.excluded["missing_device_or_source"] += 1
            continue
        if not _valid(row):
            result.excluded["invalid_interval"] += 1
            if row["metric"] == "sleep.stage" and row.get("start_at") is not None:
                invalid_by_series[key].append(row["start_at"])
            continue
        if row["metric"] == "sleep.stage":
            stages_by_series[key].append(row)
            continue
        if row.get("value_text") != SESSION_VALUE:
            result.excluded["not_a_session"] += 1
            continue
        if row["end_at"] - row["start_at"] > MAX_SESSION:
            result.excluded["session_over_24h"] += 1
            continue
        offset, assumed = _offset(row, home_zone)
        identity = (row["start_at"], offset)
        session = sessions_by_series[key].get(identity)
        if session is None:
            session = sessions_by_series[key][identity] = {
                "start_at": row["start_at"], "end_at": row["end_at"], "offset": offset, "assumed": assumed,
                "ends": {}}
        session["ends"][row["id"]] = row["end_at"]
        session["end_at"] = max(session["end_at"], row["end_at"])

    for key, session_map in sessions_by_series.items():
        ingest, device, source = key
        stages = stages_by_series.get(key, [])
        sessions = list(session_map.values())
        for session in sessions:
            contained = [s for s in stages if s["start_at"] >= session["start_at"] and s["end_at"] <= session["end_at"]]
            session["stages"] = contained
            session["asleep_rank"] = sum(ms(s["start_at"], s["end_at"]) for s in
                                         {(s["start_at"], s["end_at"], s["value_text"]): s for s in contained}.values()
                                         if stage_label(s["value_text"]) in ASLEEP)
            session["dropped"] = 0
            session["discarded"] = 0
        kept: list[dict] = []
        for session in sorted(sessions, key=lambda s: (-s["asleep_rank"], -(s["end_at"] - s["start_at"]),
                                                       s["start_at"])):
            winner = next((k for k in kept if k["start_at"] < session["end_at"] and session["start_at"] < k["end_at"]),
                          None)
            if winner is None:
                kept.append(session)
            else:
                winner["dropped"] += 1
        for stage in stages:
            if any(k["start_at"] <= stage["start_at"] and stage["end_at"] <= k["end_at"] for k in kept):
                continue
            for k in kept:  # a stage cut off by the session bounds is discarded for that night
                if k["start_at"] < stage["end_at"] and stage["start_at"] < k["end_at"]:
                    k["discarded"] += 1
        for started in invalid_by_series.get(key, []):
            for k in kept:
                if k["start_at"] <= started < k["end_at"]:
                    k["discarded"] += 1
        nights: dict[date, list] = defaultdict(list)
        for session in kept:
            day = local_day(session["end_at"], session["offset"])
            if start <= day <= end:
                nights[day].append(session)
        for day, night in sorted(nights.items()):
            result.rows.append(_night(day, night, ingest, device, source))
    return result


def _night(day, night, ingest, device, source) -> dict:
    night.sort(key=lambda s: s["start_at"])
    intervals, resolved_total = [], 0
    for ordinal, session in enumerate(night):
        merged: dict[tuple, dict] = {}
        for stage in session["stages"]:
            identity = (stage["start_at"], stage["end_at"], stage_label(stage["value_text"]))
            item = merged.setdefault(identity, {"start_at": stage["start_at"], "end_at": stage["end_at"],
                                                "stage": identity[2], "ids": [], "order": 0})
            item["ids"].append(stage["id"])
            item["order"] = max(item["order"], stage["id"])
        pieces, resolved = paint(list(merged.values()))
        resolved_total += resolved
        for piece in pieces:
            intervals.append({
                "session_ordinal": ordinal, "stage": piece["stage"], "start_at": piece["start_at"],
                "end_at": piece["end_at"], "offset": session["offset"], "assumed": session["assumed"],
                "flags": ["overlap_resolved"] if piece.get("overlap_resolved") else [],
                "stage_ids": sorted(piece["ids"]),
                "session_ids": sorted(i for i, e in session["ends"].items() if e >= piece["end_at"])})
    intervals.sort(key=lambda item: (item["start_at"], item["end_at"]))
    totals = Counter()
    for interval in intervals:
        totals[interval["stage"]] += ms(interval["start_at"], interval["end_at"])
    session_ms = sum(ms(s["start_at"], s["end_at"]) for s in night)
    covered = sum(totals.values())
    dropped = sum(s["dropped"] for s in night)
    discarded = sum(s["discarded"] for s in night)
    main = main_session([
        {"ordinal": o, "start_at": s["start_at"], "end_at": s["end_at"],
         "asleep_ms": sum(ms(i["start_at"], i["end_at"]) for i in intervals
                          if i["session_ordinal"] == o and i["stage"] in ASLEEP)} for o, s in enumerate(night)])
    main_session_ms = ms(night[main]["start_at"], night[main]["end_at"])
    main_covered = sum(ms(i["start_at"], i["end_at"]) for i in intervals if i["session_ordinal"] == main)
    flags = []
    if dropped or resolved_total or discarded or main_session_ms - main_covered > UNCOVERED_PARTIAL_MS:
        flags.append("partial")
    if dropped or resolved_total:
        flags.append("overlap_resolved")
    if any(s["assumed"] for s in night):
        flags.append("offset_assumed")
    return {
        "day": day, "source_key": source_key("sleep", ingest_source=ingest, device_code=device, source_code=source),
        "device_code": device, "source_code": source,
        "sleep_ms": sum(totals[s] for s in ASLEEP) if any(i["stage"] in ASLEEP for i in intervals) else None,
        "session_ms": session_ms, "covered_ms": covered, "awake_ms": totals["awake"], "nap_ms": totals["nap"],
        "unknown_ms": totals["unknown"], "session_count": len(night), "conflict_count": dropped + resolved_total,
        "awakening_count": sum(interruptions([i for i in intervals if i["session_ordinal"] == o])
                               for o in range(len(night))),
        "boundary_variant_count": sum(len(set(s["ends"].values())) - 1 for s in night),
        "flags": flags,
        "sessions": [{"start_at": s["start_at"], "end_at": s["end_at"], "offset": s["offset"],
                      "assumed": s["assumed"], "ids": sorted(s["ends"])} for s in night],
        "intervals": intervals,
    }


def load(conn, subject: str, window) -> list[dict]:
    return conn.execute(
        f"""SELECT o.id, o.metric, o.value_text, o.start_at, o.end_at, o.timezone_name, o.device_code,
                   o.source_code, o.ingest_source
              FROM health.observations o
             WHERE {INPUT_FILTER} AND o.unit = 'interval'
             ORDER BY o.start_at, o.id""", window.params(subject, SPEC.input_metrics)).fetchall()


def write(conn, subject: str, method: str, derived: Derived) -> int:
    with conn.cursor() as cur:
        for row in derived.rows:
            key = (subject, row["day"], row["source_key"], method)
            cur.execute(
                """INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code,
                       source_code, sleep_ms, session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count,
                       conflict_count, awakening_count, boundary_variant_count, flags)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (*key, row["device_code"], row["source_code"], row["sleep_ms"], row["session_ms"], row["covered_ms"],
                 row["awake_ms"], row["nap_ms"], row["unknown_ms"], row["session_count"], row["conflict_count"],
                 row["awakening_count"], row["boundary_variant_count"], row["flags"]))
            for ordinal, session in enumerate(row["sessions"]):
                cur.execute(
                    """INSERT INTO wellbeing.sleep_sessions (subject_key, day, source_key, method_version, ordinal,
                           start_at, end_at, utc_offset_minutes, offset_assumed) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (*key, ordinal, session["start_at"], session["end_at"], session["offset"], session["assumed"]))
                cur.executemany(
                    """INSERT INTO wellbeing.sleep_session_observations (subject_key, day, source_key, method_version,
                           ordinal, observation_id) VALUES (%s, %s, %s, %s, %s, %s)""",
                    [(*key, ordinal, ident) for ident in session["ids"]])
            for ordinal, interval in enumerate(row["intervals"]):
                cur.execute(
                    """INSERT INTO wellbeing.sleep_intervals (subject_key, day, source_key, method_version, ordinal,
                           stage, start_at, end_at, utc_offset_minutes, offset_assumed, session_ordinal, flags)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (*key, ordinal, interval["stage"], interval["start_at"], interval["end_at"], interval["offset"],
                     interval["assumed"], interval["session_ordinal"], interval["flags"]))
                links = [(i, "stage") for i in interval["stage_ids"]] + [(i, "session") for i in interval["session_ids"]]
                cur.executemany(
                    """INSERT INTO wellbeing.sleep_interval_observations (subject_key, day, source_key,
                           method_version, ordinal, role, observation_id) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(*key, ordinal, role, ident) for ident, role in links])
    return len(derived.rows)


SPEC = MetricSpec(name="sleep", lock="sleep_refresh", tables=("wellbeing.sleep_days",),
                  input_metrics=("sleep.session", "sleep.stage"), margin_days=2, batch_cap=20000,
                  load=load, derive=derive, write=write)


# ---- Reads ----------------------------------------------------------------------------------

SERIES = series.SeriesTable(
    name="sleep", table="wellbeing.sleep_days",
    weight="max(t.covered_ms) DESC, max(t.session_ms) DESC",
    aggregates="""count(*) AS recorded_days, count(t.sleep_ms) AS observed_days,
                  round(avg(t.sleep_ms))::bigint AS mean_sleep_ms, round(avg(t.session_ms))::bigint AS mean_session_ms,
                  sum(t.session_count) AS session_count, sum(t.conflict_count) AS conflict_count,
                  round(avg(t.awakening_count), 2) AS mean_awakening_count, count(t.awakening_count) AS awakening_days,
                  bool_or('partial' = ANY(t.flags)) AS partial""")

GRAPH_INTERVALS_MAX = 5000
TIMING_SESSIONS_MAX = 100
TIMING_INTERVALS_MAX = 1000
EVIDENCE_MAX = 20

_DAY_COLUMNS = """day, source_key, method_version, device_code, source_code, sleep_ms, session_ms, covered_ms,
                  awake_ms, nap_ms, unknown_ms, session_count, conflict_count, awakening_count,
                  boundary_variant_count, flags, refreshed_at"""


def _sessions(conn, subject, day, source):
    return conn.execute(
        """SELECT s.ordinal, s.start_at, s.end_at, s.utc_offset_minutes, s.offset_assumed,
                  count(i.ordinal) AS interval_count,
                  COALESCE(sum(EXTRACT(EPOCH FROM (i.end_at - i.start_at)) * 1000)
                           FILTER (WHERE i.stage IN ('deep', 'light', 'dream')), 0)::bigint AS asleep_ms
             FROM wellbeing.sleep_sessions s
             LEFT JOIN wellbeing.sleep_intervals i
               ON (i.subject_key, i.day, i.source_key, i.method_version, i.session_ordinal)
                = (s.subject_key, s.day, s.source_key, s.method_version, s.ordinal)
            WHERE s.subject_key = %s AND s.day = %s AND s.source_key = %s
            GROUP BY s.ordinal, s.start_at, s.end_at, s.utc_offset_minutes, s.offset_assumed
            ORDER BY s.ordinal LIMIT 101""", (subject, day, source)).fetchall()


def main_session(sessions: list[dict]) -> int | None:
    """The night's main session: most asleep time, then the longer session, then the lower
    ordinal (wellbeing.md §3.1). Naps never count as asleep."""
    if not sessions:
        return None
    best = min(sessions, key=lambda s: (-s["asleep_ms"], -(s["end_at"] - s["start_at"]), s["ordinal"]))
    return best["ordinal"]


def graph(conn, subject: str, day: date, source: str) -> dict:
    """Day graph: summary, sessions (with the main session), compact segments
    ``[ordinal, session, stage, start_ms, end_ms]`` (adjacent same-stage pieces merged)."""
    series.begin_read(conn)
    summary = conn.execute(f"SELECT {_DAY_COLUMNS} FROM wellbeing.sleep_days WHERE subject_key = %s AND day = %s "
                           "AND source_key = %s ORDER BY method_version LIMIT 1", (subject, day, source)).fetchone()
    if summary is None:
        return {"day": day, "source_key": source, "summary": None, "sessions": [], "main_session": None,
                "segments": [], "truncated": False}
    sessions = _sessions(conn, subject, day, source)
    intervals = conn.execute(
        """SELECT ordinal, session_ordinal, stage, start_at, end_at, flags FROM wellbeing.sleep_intervals
            WHERE subject_key = %s AND day = %s AND source_key = %s ORDER BY ordinal LIMIT %s""",
        (subject, day, source, GRAPH_INTERVALS_MAX + 1)).fetchall()
    segments = []
    for row in intervals[:GRAPH_INTERVALS_MAX]:
        segment = [row["ordinal"], row["session_ordinal"], row["stage"], ms(EPOCH, row["start_at"]),
                   ms(EPOCH, row["end_at"])]
        if segments and segments[-1][1:3] == segment[1:3] and segments[-1][4] == segment[3]:
            segments[-1][4] = segment[4]
        else:
            segments.append(segment)
    return {"day": day, "source_key": source, "summary": summary, "sessions": sessions[:100],
            "main_session": main_session(sessions[:100]), "segments": segments,
            "truncated": len(sessions) > 100 or len(intervals) > GRAPH_INTERVALS_MAX}


def range_source(conn, subject: str, start: date, end: date) -> str | None:
    """The source with the most recorded stage time in [start, end) (auto for timing)."""
    row = conn.execute(
        """SELECT source_key FROM wellbeing.sleep_days WHERE subject_key = %s AND day >= %s AND day < %s
            GROUP BY source_key ORDER BY sum(covered_ms) DESC, source_key LIMIT 1""", (subject, start, end)).fetchone()
    return row["source_key"] if row else None


def timing(conn, subject: str, start: date, end: date, source: str | None) -> dict:
    """Sessions of up to 7 wake days (end exclusive) with asleep/awake/nap segments; without
    a source (or ``auto``) the range's source with the most recorded stage time."""
    series.begin_read(conn)
    if source is None or source == series.AUTO:
        source = range_source(conn, subject, start, end)
    if source is None:
        return {"start": start, "end": end, "source_key": None, "items": [], "truncated": False}
    sessions = conn.execute(
        """SELECT day, ordinal, start_at, end_at, utc_offset_minutes, offset_assumed FROM wellbeing.sleep_sessions
            WHERE subject_key = %s AND source_key = %s AND day >= %s AND day < %s
            ORDER BY day, ordinal LIMIT %s""", (subject, source, start, end, TIMING_SESSIONS_MAX + 1)).fetchall()
    # The timing view only distinguishes asleep / awake / nap / unknown, so consecutive
    # intervals of the same kind are merged in SQL ("gaps and islands"). A night of ~500
    # stage intervals becomes a few dozen segments, and the cap applies to segments.
    intervals = conn.execute(
        """WITH typed AS (
               SELECT day, session_ordinal, start_at, end_at,
                      CASE WHEN stage = ANY(%s) THEN 'asleep' ELSE stage END AS stage
                 FROM wellbeing.sleep_intervals
                WHERE subject_key = %s AND source_key = %s AND day >= %s AND day < %s),
           marked AS (
               SELECT *, CASE WHEN lag(stage) OVER w = stage AND lag(end_at) OVER w = start_at
                              THEN 0 ELSE 1 END AS starts_island
                 FROM typed
               WINDOW w AS (PARTITION BY day, session_ordinal ORDER BY start_at)),
           islands AS (
               SELECT *, sum(starts_island) OVER (PARTITION BY day, session_ordinal ORDER BY start_at) AS island
                 FROM marked)
           SELECT day, session_ordinal, stage, min(start_at) AS start_at, max(end_at) AS end_at
             FROM islands
            GROUP BY day, session_ordinal, island, stage
            ORDER BY day, session_ordinal, min(start_at) LIMIT %s""",
        (sorted(ASLEEP), subject, source, start, end, TIMING_INTERVALS_MAX + 1)).fetchall()
    lookup = {(row["day"], row["ordinal"]): {**row, "segments": []} for row in sessions[:TIMING_SESSIONS_MAX]}
    for interval in intervals[:TIMING_INTERVALS_MAX]:
        item = lookup.get((interval["day"], interval["session_ordinal"]))
        if item is None:
            continue
        stage = "asleep" if interval["stage"] in ASLEEP else interval["stage"]
        segments = item["segments"]
        if segments and segments[-1]["stage"] == stage and segments[-1]["end_at"] == interval["start_at"]:
            segments[-1]["end_at"] = interval["end_at"]
        else:
            segments.append({"stage": stage, "start_at": interval["start_at"], "end_at": interval["end_at"]})
    return {"start": start, "end": end, "source_key": source, "items": list(lookup.values()),
            "truncated": len(sessions) > TIMING_SESSIONS_MAX or len(intervals) > TIMING_INTERVALS_MAX}


def evidence(conn, subject: str, day: date, source: str, ordinal: int) -> dict | None:
    """Up to 20 citations (role, path, sha256, record key, type) of one interval."""
    series.begin_read(conn)
    if conn.execute("SELECT 1 FROM wellbeing.sleep_intervals WHERE subject_key = %s AND day = %s AND source_key = %s "
                    "AND ordinal = %s", (subject, day, source, ordinal)).fetchone() is None:
        return None
    rows = conn.execute(
        """SELECT DISTINCT l.role, sf.path, sf.sha256, sr.record_key, sr.type_code
             FROM wellbeing.sleep_interval_observations l
             JOIN health.observation_sources os ON os.observation_id = l.observation_id AND os.subject_key = l.subject_key
             JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
             JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
            WHERE l.subject_key = %s AND l.day = %s AND l.source_key = %s AND l.ordinal = %s
              AND sf.evidence_domain = 'wellbeing'
            ORDER BY l.role, sf.path, sr.record_key, sr.type_code, sf.sha256 LIMIT %s""",
        (subject, day, source, ordinal, EVIDENCE_MAX + 1)).fetchall()
    return {"day": day, "source_key": source, "ordinal": ordinal, "items": rows[:EVIDENCE_MAX],
            "truncated": len(rows) > EVIDENCE_MAX}
