"""Chart views (one response per chart) and the wellbeing part of the overview.

``view(conn, subject, metric, window, anchor, ...)`` answers ``GET
/api/wellbeing/{metric}/view?window=&anchor=`` with everything one chart needs: the
period bounds, the series at the window's resolution (wellbeing.md §7.4), the sources,
the extent, goals or reference, and the extra parts of the window (Day detail, sleep
comparison period and timing).

| Metric           | day                      | week, month | year  | 3y    | 10y   | extras |
|------------------|--------------------------|-------------|-------|-------|-------|--------|
| sleep            | graph of the day + 7-day timing | day  | day   | week  | month | month/year: previous period at day resolution; week: timing |
| weight           | 10-year lookback (month) + day detail | day | day | week | month | |
| bp               | not offered (400)        | day         | day   | week  | month | reference |
| heart-rate, spo2 | day samples              | day         | month | month | month | |
| activity         | hours + day detail (workouts: day detail) | day | month | month | month | goals |
| body             | lookback (month) + entries of the day | day | day | week | month | latest values |

Window bounds are UTC calendar dates like the legacy UI (``stats-time.ts``): week starts
on Monday, month/year on the first day, 3y/10y end with the anchor's year.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from . import activity, blood_pressure, body, heart_rate, series, sleep, spo2, weight
from .common import METHODS, MIN_DAY

WINDOWS = ("day", "week", "month", "year", "3y", "10y")
VIEW_METRICS = ("sleep", "weight", "bp", "heart-rate", "spo2", "activity", "body")


class WindowNotSupported(ValueError):
    """The metric has no view for this window (blood pressure Day)."""


def _add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February
        return day.replace(year=day.year + years, day=28)


def window_bounds(window: str, anchor: date) -> tuple[date, date]:
    """``[start, end)`` of the window containing ``anchor``."""
    series.check_day(anchor)
    if window == "day":
        return anchor, anchor + timedelta(days=1)
    if window == "week":
        start = anchor - timedelta(days=anchor.weekday())
        return start, start + timedelta(days=7)
    if window == "month":
        start = anchor.replace(day=1)
        return start, series.bucket_end(start, "month")
    if window not in WINDOWS:
        raise series.RangeError("window must be day, week, month, year, 3y or 10y")
    years = {"year": 1, "3y": 3, "10y": 10}[window]
    start = date(anchor.year - years + 1, 1, 1)
    return max(start, MIN_DAY), date(anchor.year + 1, 1, 1)


def previous_bounds(window: str, start: date, end: date) -> tuple[date, date]:
    if window == "month":
        previous = (start - timedelta(days=1)).replace(day=1)
        return previous, start
    return _add_years(start, -1), start


RESOLUTIONS = {
    "sleep": {"week": "day", "month": "day", "year": "day", "3y": "week", "10y": "month"},
    "weight": {"week": "day", "month": "day", "year": "day", "3y": "week", "10y": "month"},
    "body": {"week": "day", "month": "day", "year": "day", "3y": "week", "10y": "month"},
    "bp": {"week": "day", "month": "day", "year": "day", "3y": "week", "10y": "month"},
    "heart-rate": {"week": "day", "month": "day", "year": "month", "3y": "month", "10y": "month"},
    "spo2": {"week": "day", "month": "day", "year": "month", "3y": "month", "10y": "month"},
    "activity": {"day": "hour", "week": "day", "month": "day", "year": "month", "3y": "month", "10y": "month"},
}


def _extent(buckets: list[dict], low: str, high: str) -> dict | None:
    lows = [Decimal(str(b[low])) for b in buckets if b.get(low) is not None]
    highs = [Decimal(str(b[high])) for b in buckets if b.get(high) is not None]
    if not lows or not highs:
        return None
    return {"minimum": str(min(lows)), "maximum": str(max(highs))}


def _dominant(result: dict) -> str | None:
    selected = result.get("selected_source")
    if selected and selected != series.AUTO:
        return selected
    counts: dict[str, int] = {}
    for row in result.get("buckets", []):
        if row.get("source_key"):
            counts[row["source_key"]] = counts.get(row["source_key"], 0) + row.get("days", 1)
    return min(counts, key=lambda key: (-counts[key], key)) if counts else None


def view(conn, subject: str, metric: str, window: str, anchor: date, source: str | None = None,
         activity_metric: str = "move", measurement: str = "body_composition.fat_percentage") -> dict:
    if metric not in VIEW_METRICS:
        raise series.RangeError("unknown metric")
    if window not in WINDOWS:
        raise series.RangeError("window must be day, week, month, year, 3y or 10y")
    series.check_source(source)
    start, end = window_bounds(window, anchor)
    base = {"metric": metric, "window": window, "anchor": anchor, "start": start, "end": end}

    if metric == "sleep":
        result = {**base, "method": METHODS["sleep"], "unit": "ms"}
        if window == "day":
            graph_source = series.resolve_day_source(conn, sleep.SERIES, subject, anchor, source)
            result["resolution"] = "day"
            result["series"] = sleep.read_series(conn, subject, anchor - timedelta(days=6), end,
                                                  "day", source)
            result["day"] = sleep.graph(conn, subject, anchor, graph_source) if graph_source else None
            timing_source = graph_source
            timing_start = anchor - timedelta(days=6)
        else:
            resolution = RESOLUTIONS["sleep"][window]
            result["resolution"] = resolution
            result["series"] = sleep.read_series(conn, subject, start, end, resolution, source)
            result["day"] = None
            timing_source = _dominant(result["series"]) if window == "week" else None
            timing_start = start
            if window in ("month", "year"):
                prev_start, prev_end = previous_bounds(window, start, end)
                result["comparison"] = sleep.read_series(conn, subject, prev_start, prev_end, "day",
                                                          source)
        result.setdefault("comparison", None)
        result["timing"] = (sleep.timing(conn, subject, timing_start, timing_start + timedelta(days=7), timing_source)
                            if timing_source else None)
        result["extent"] = _extent(result["series"]["buckets"], "mean_sleep_ms", "mean_sleep_ms")
        return series.exact(result)

    if metric in ("weight", "body"):
        is_weight = metric == "weight"
        if not is_weight:
            body.check_metric(measurement)
        if window == "day":
            lookback = max(_add_years(end, -10), MIN_DAY)
            span, resolution = (lookback, end), "month"
        else:
            span, resolution = (start, end), RESOLUTIONS[metric][window]
        if is_weight:
            data = series.read_series(conn, weight.SERIES, subject, span[0], span[1], resolution, source)
            day = weight.day_detail(conn, subject, anchor, source) if window == "day" else None
        else:
            data = body.read_series(conn, subject, measurement, span[0], span[1], resolution, source)
            day = {"entries": body.entries(conn, subject, anchor, measurement)} if window == "day" else None
        result = {**base, "resolution": resolution, "series": data, "day": day,
                  "unit": "kg" if is_weight else body.UNITS[measurement],
                  "extent": _extent(data["buckets"], "minimum", "maximum")}
        if is_weight:
            result["method"] = METHODS["weight"]
        else:
            result["measurement"] = measurement
            result["latest"] = body.latest(conn, subject, (measurement,))[measurement]
        return series.exact(result)

    if metric == "bp":
        if window == "day":
            raise WindowNotSupported("blood pressure has no day view; use week or longer")
        resolution = RESOLUTIONS["bp"][window]
        data = blood_pressure.read_series(conn, subject, start, end, resolution, source)
        return series.exact({**base, "method": METHODS["blood_pressure"], "unit": "mmHg", "resolution": resolution,
                             "series": data, "day": None, "extent": data["extent"], "reference": data["reference"]})

    if metric in ("heart-rate", "spo2"):
        module = heart_rate if metric == "heart-rate" else spo2
        name = "heart_rate" if metric == "heart-rate" else "spo2"
        if window == "day":
            day = module.day_detail(conn, subject, anchor, source)
            data, resolution = None, "day"
            extent = None
            if day["summary"]:
                extent = {"minimum": day["summary"]["minimum"], "maximum": day["summary"]["maximum"]}
        else:
            resolution = RESOLUTIONS[metric][window]
            data = module.read_series(conn, subject, start, end, resolution, source)
            day = None
            extent = _extent(data["buckets"], "minimum", "maximum")
        return series.exact({**base, "method": METHODS[name], "unit": "bpm" if name == "heart_rate" else "%",
                             "resolution": resolution, "series": data, "day": day, "extent": extent})

    # activity
    workouts = activity_metric == activity.WORKOUTS
    if not workouts:
        activity.check_metric(activity_metric)
    resolution = "day" if workouts and window == "day" else RESOLUTIONS["activity"][window]
    data = activity.read_series(conn, subject, start, end, resolution, activity_metric, source)
    table = activity.WORKOUT_SERIES if workouts else activity.DAY_SERIES
    day = activity.day_detail(conn, subject, anchor, source, table=table) if window == "day" else None
    field = "value_num" if resolution == "hour" else "total"
    values = [Decimal(str(b[field])) for b in data["buckets"] if b.get(field) is not None]
    return series.exact({**base, "activity_metric": activity_metric, "unit": activity.UNITS[activity_metric],
                         "method": data["method"], "resolution": resolution, "series": data, "day": day,
                         "goals": activity.goals(conn, subject), "goal": data["goal"],
                         "extent": {"minimum": str(min(values)), "maximum": str(max(values))} if values else None})


# ---- Overview -------------------------------------------------------------------------------

def empty_overview() -> dict:
    """The wellbeing part of ``GET /api/overview`` when there is nothing to show."""
    return {"available": False, "today": None, "weight": None, "blood_pressure": None, "sleep": None,
            "activity": activity.empty_overview(), "resting_heart_rate": None, "spo2": None, "body": None}


def last_sleep(conn, subject: str, today: date) -> dict | None:
    row = conn.execute(
        """SELECT day, source_key, sleep_ms, session_ms, session_count, device_code, flags, sleep_onset_at,
                  final_wake_at, utc_offset_minutes, stage_coverage
             FROM wellbeing.sleep_days WHERE subject_key = %s AND day <= %s
            ORDER BY day DESC, covered_ms DESC, source_key LIMIT 1""", (subject, today)).fetchone()
    if row is None:
        return None
    timed = sleep.with_timing(row)
    return series.exact({"date": row["day"], "sleep_ms": row["sleep_ms"], "session_ms": row["session_ms"],
                         "session_count": row["session_count"], "source_key": row["source_key"],
                         "device_code": row["device_code"], "flags": row["flags"],
                         "flag_reasons": timed["flag_reasons"], "sleep_onset_at": timed["sleep_onset_at"],
                         "sleep_onset_local": timed["sleep_onset_local"], "final_wake_at": timed["final_wake_at"],
                         "final_wake_local": timed["final_wake_local"], "asleep_span_ms": timed["asleep_span_ms"],
                         "stage_coverage": row["stage_coverage"], "domain": "wellbeing"})


def overview(conn, subject: str) -> dict:
    """Latest weight (with BMI), latest BP (with category), last night's sleep, today's and
    yesterday's activity against the goals, resting heart rate, latest SpO2 and the latest
    body-composition values; each with date and source."""
    series.begin_read(conn)
    row = conn.execute("SELECT (now() AT TIME ZONE home_timezone)::date AS today FROM health.subjects "
                       "WHERE subject_key = %s", (subject,)).fetchone()
    if row is None:
        return empty_overview()
    today = row["today"]
    composition = body.latest(conn, subject, body.COMPOSITION)
    result = {
        "today": today,
        "weight": weight.latest(conn, subject),
        "blood_pressure": blood_pressure.latest(conn, subject),
        "sleep": last_sleep(conn, subject, today),
        "activity": activity.overview(conn, subject, today),
        "resting_heart_rate": heart_rate.latest_resting(conn, subject),
        "spo2": spo2.latest(conn, subject),
        "body": composition,
    }
    available = any(result[key] is not None for key in ("weight", "blood_pressure", "sleep", "resting_heart_rate",
                                                         "spo2")) \
        or any(result["activity"][label]["source_key"] for label in ("today", "yesterday")) \
        or any(value is not None for value in composition.values())
    return series.exact({"available": available, **result})
