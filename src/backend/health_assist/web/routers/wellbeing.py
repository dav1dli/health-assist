"""Wellbeing routes under ``/api/wellbeing`` (reads: reader+; manual entry: user+; subject-scoped).

| Method | Path                                   | Query / body                                                        |
|--------|----------------------------------------|---------------------------------------------------------------------|
| GET    | /sleep/series                          | `start,end` (end exclusive), `resolution day\\|week\\|month`, `source` |
| GET    | /sleep/graph                           | `day`, `source`                                                     |
| GET    | /sleep/timing                          | `start,end` (≤ 7 days), `source`                                    |
| GET    | /sleep/evidence                        | `day`, `source` (key), `ordinal`                                    |
| GET    | /weight/series, /weight/day            | series as above; day: `day,source,after,limit≤100`                 |
| GET    | /body/series, /body/latest             | `measurement`, series params                                        |
| POST   | /body/measurements                     | `{measurement, day, value}` (user)                                  |
| GET    | /bp/series, /bp/day                    | series; day: `day,source,after (pair key),limit≤100`                |
| GET    | /heart-rate/series, /heart-rate/day    | series; day: `day,source`                                           |
| GET    | /spo2/series, /spo2/day                | series; day: `day,source`                                           |
| GET    | /activity/series                       | `metric move\\|exercise\\|steps`, `resolution hour\\|day\\|week\\|month` |
| GET    | /activity/day, /activity/workout, /activity/workout-heart-rate | `day,source,after,limit`; `source,workout` |
| GET    | /{metric}/view                         | `window day\\|week\\|month\\|year\\|3y\\|10y`, `anchor`, `source`     |

``source`` is a 64-hex series key or ``auto`` (series.py: per day the source with the most
data); omitted = the only source, or auto when there are several. Decimals are strings.

Errors: 400 ``invalid_range`` (dates, resolution, bucket count, metric), 400
``window_not_supported`` (blood pressure day view), 400 ``invalid_measurement`` (manual
entry rejected by the database function), 404 ``interval_not_found`` /
``workout_not_found``. With the schema not initialized reads answer an empty shape and the
manual entry 409 ``schema_not_initialized``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ...db import SCHEMA_MISSING_SQLSTATES
from ...wellbeing import activity, blood_pressure, body, heart_rate, series, sleep, spo2, views, weight
from ..authorization import Caller, current_caller, require, resolve_subject
from ..errors import ApiError, schema_not_initialized
from .profile import IsoDate

read_router = APIRouter(prefix="/api/wellbeing", dependencies=[require("reader")], tags=["wellbeing"])
write_router = APIRouter(prefix="/api/wellbeing", dependencies=[require("user")], tags=["wellbeing"])

def SourceQuery():  # noqa: N802 - a fresh FieldInfo per parameter
    return Query(None, pattern=r"^([a-f0-9]{64}|auto)$", description="series key or auto")


def KeyQuery():  # noqa: N802
    return Query(..., pattern=r"^[a-f0-9]{64}$")
Resolution = Literal["day", "week", "month"]


def _read(request: Request, subject: str | None, action, empty):
    if subject is None:
        return empty()
    try:
        with request.app.state.database.connection("web_read") as conn:
            return action(conn)
    except views.WindowNotSupported as exc:
        raise ApiError(400, "window_not_supported", str(exc)) from None
    except series.RangeError as exc:
        raise ApiError(400, "invalid_range", str(exc)) from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return empty()
        raise


def _empty_series(**extra):
    return lambda: {"sources": [], "sources_truncated": False, "selected_source": None, "auto_rule": None,
                    "buckets": [], **extra}


def _empty_day(day, **extra):
    return lambda: {"day": day, "source_key": None, "summary": None, **extra}


# ---- Sleep ----------------------------------------------------------------------------------

@read_router.get("/sleep/series")
def sleep_series(request: Request, start: IsoDate, end: IsoDate, resolution: Resolution = "day",
                 source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Per bucket: recorded/observed days, mean sleep and session time, sessions, conflicts,
    mean awakenings, stage coverage (mean, lowest), asleep span, fell asleep / woke up (a
    bucket of one night), flags with reasons, source."""
    return _read(request, subject, lambda conn: {"method": sleep.SPEC.method, **sleep.read_series(
        conn, subject, start, end, resolution, source)}, _empty_series())


@read_router.get("/sleep/graph")
def sleep_graph(request: Request, day: IsoDate, source: str | None = SourceQuery(),
                subject: str | None = Depends(resolve_subject)):
    """One night: summary (in bed, fell asleep, woke up, asleep span, stage coverage, flags
    with reasons), sessions, the main session, compact stage segments."""
    def action(conn):
        series.begin_read(conn)
        chosen = series.resolve_day_source(conn, sleep.SERIES, subject, day, source)
        if chosen is None:
            return {"day": day, "source_key": None, "summary": None, "sessions": [], "main_session": None,
                    "segments": [], "truncated": False}
        return sleep.graph(conn, subject, day, chosen)
    return _read(request, subject, action, _empty_day(day, sessions=[], main_session=None, segments=[],
                                                      truncated=False))


@read_router.get("/sleep/timing")
def sleep_timing(request: Request, start: IsoDate, end: IsoDate, source: str | None = SourceQuery(),
                 subject: str | None = Depends(resolve_subject)):
    """Sessions and asleep/awake segments of up to 7 wake days."""
    def action(conn):
        series.check_range(start, end, "day", max_days=7)
        return sleep.timing(conn, subject, start, end, source)
    return _read(request, subject, action, lambda: {"start": start, "end": end, "source_key": None, "items": [],
                                                    "truncated": False})


@read_router.get("/sleep/evidence")
def sleep_evidence(request: Request, day: IsoDate, source: str = KeyQuery(),
                   ordinal: int = Query(..., ge=0, le=2147483647), subject: str | None = Depends(resolve_subject)):
    """Up to 20 citations of one stage interval."""
    def action(conn):
        found = sleep.evidence(conn, subject, day, source, ordinal)
        if found is None:
            raise ApiError(404, "interval_not_found", "No such sleep interval.")
        return found
    return _read(request, subject, action, lambda: {"day": day, "source_key": source, "ordinal": ordinal,
                                                    "items": [], "truncated": False})


# ---- Weight and body measurements -----------------------------------------------------------

@read_router.get("/weight/series")
def weight_series(request: Request, start: IsoDate, end: IsoDate, resolution: Resolution = "day",
                  source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Per bucket: the latest recorded day's weight (kg), min/max, samples, source."""
    return _read(request, subject, lambda conn: {"method": weight.SPEC.method, "unit": "kg", **series.read_series(
        conn, weight.SERIES, subject, start, end, resolution, source)}, _empty_series(unit="kg"))


@read_router.get("/weight/day")
def weight_day(request: Request, day: IsoDate, source: str | None = SourceQuery(),
               after: int = Query(0, ge=0, le=9223372036854775807), limit: int = Query(100, ge=1, le=100),
               subject: str | None = Depends(resolve_subject)):
    """Summary, BMI (weight of the day and the height in effect that day) with the adult
    category, change from the previous recorded day, samples and citations."""
    return _read(request, subject, lambda conn: weight.day_detail(conn, subject, day, source, after, limit),
                 _empty_day(day, samples=[], change=None, bmi=None, bmi_category=None))


Measurement = Literal["body_weight", "body_composition.fat_percentage", "body_composition.muscle_mass",
                      "body_composition.total_body_water_percentage", "body_composition.waist_circumference"]


@read_router.get("/body/series")
def body_series(request: Request, measurement: Measurement, start: IsoDate, end: IsoDate,
                resolution: Resolution = "day", source: str | None = SourceQuery(),
                subject: str | None = Depends(resolve_subject)):
    """Series of one body measurement (latest value per bucket, min/max, origins)."""
    return _read(request, subject, lambda conn: body.read_series(conn, subject, measurement, start, end, resolution,
                                                                 source),
                 _empty_series(metric=measurement, unit=body.UNITS[measurement]))


@read_router.get("/body/latest")
def body_latest(request: Request, subject: str | None = Depends(resolve_subject)):
    """Newest value of every body measurement (``null`` when none)."""
    return _read(request, subject, lambda conn: {"items": body.latest(conn, subject)},
                 lambda: {"items": {metric: None for metric in body.METRICS}})


class MeasurementEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    measurement: Measurement
    day: IsoDate
    value: Annotated[Decimal, Field(allow_inf_nan=False, max_digits=12)]


@write_router.post("/body/measurements")
def post_measurement(body_in: MeasurementEntry, request: Request, subject: str | None = Depends(resolve_subject),
                     caller: Caller = Depends(current_caller)):
    """Record a body measurement for a day (manual entry; the newest entry of a day wins).
    A body-weight entry also queues a weight refresh of that day."""
    if subject is None:
        raise schema_not_initialized()
    try:
        with request.app.state.database.connection("web_write") as conn:
            return body.add_measurement(conn, subject, body_in.measurement, body_in.day, body_in.value,
                                        caller.identity.key)
    except body.MeasurementInvalid:
        raise ApiError(400, "invalid_measurement", "The measurement is not valid (range, day or precision).") \
            from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES or exc.sqlstate == "42883":  # function missing: schema too old
            raise schema_not_initialized() from None
        raise


# ---- Blood pressure, heart rate, SpO2 --------------------------------------------------------

@read_router.get("/bp/series")
def bp_series(request: Request, start: IsoDate, end: IsoDate, resolution: Resolution = "day",
              source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Per bucket: latest reading with its adult category, count, extremes and means; the
    reference (thresholds and bands from one table) and the extent."""
    return _read(request, subject, lambda conn: {"method": blood_pressure.SPEC.method, **blood_pressure.read_series(
        conn, subject, start, end, resolution, source)}, _empty_series(extent=None))


@read_router.get("/bp/day")
def bp_day(request: Request, day: IsoDate, source: str | None = SourceQuery(),
           after: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"), limit: int = Query(100, ge=1, le=100),
           subject: str | None = Depends(resolve_subject)):
    """All readings of a day (classified), the current reading, all-history extremes, citations."""
    return _read(request, subject, lambda conn: blood_pressure.day_detail(conn, subject, day, source, after, limit),
                 lambda: {"day": day, "source_key": None, "count": 0, "measurements": [], "current": None,
                          "extrema": []})


@read_router.get("/heart-rate/series")
def heart_rate_series(request: Request, start: IsoDate, end: IsoDate, resolution: Resolution = "day",
                      source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Per bucket: min, max, sample mean, samples; resting heart rate alongside."""
    return _read(request, subject, lambda conn: {"method": heart_rate.SPEC.method, **heart_rate.read_series(
        conn, subject, start, end, resolution, source)}, _empty_series(unit="bpm", resting=None))


@read_router.get("/heart-rate/day")
def heart_rate_day(request: Request, day: IsoDate, source: str | None = SourceQuery(),
                   subject: str | None = Depends(resolve_subject)):
    """Day summary, up to 2000 samples and the resting heart rate of the day."""
    return _read(request, subject, lambda conn: heart_rate.day_detail(conn, subject, day, source),
                 _empty_day(day, samples=[], truncated=False, resting=None))


@read_router.get("/spo2/series")
def spo2_series(request: Request, start: IsoDate, end: IsoDate, resolution: Resolution = "day",
                source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Per bucket: min, max, sample mean and samples of oxygen saturation (%)."""
    return _read(request, subject, lambda conn: {"method": spo2.SPEC.method, **spo2.read_series(
        conn, subject, start, end, resolution, source)}, _empty_series(unit="%"))


@read_router.get("/spo2/day")
def spo2_day(request: Request, day: IsoDate, source: str | None = SourceQuery(),
             subject: str | None = Depends(resolve_subject)):
    """Day summary and up to 2000 samples."""
    return _read(request, subject, lambda conn: spo2.day_detail(conn, subject, day, source),
                 _empty_day(day, samples=[], truncated=False))


# ---- Activity -------------------------------------------------------------------------------

ActivityMetric = Literal["move", "exercise", "steps"]


@read_router.get("/activity/series")
def activity_series(request: Request, start: IsoDate, end: IsoDate, metric: ActivityMetric = "move",
                    resolution: Literal["hour", "day", "week", "month"] = "day",
                    source: str | None = SourceQuery(), subject: str | None = Depends(resolve_subject)):
    """Ring values per bucket (hour: one day's hourly values with ``hourly_complete``),
    summary, workout breakdown and the goal."""
    return _read(request, subject, lambda conn: activity.read_series(conn, subject, start, end, resolution, metric,
                                                                     source),
                 _empty_series(metric=metric, unit=activity.UNITS[metric], goal=None, summary=None, breakdown=[]))


@read_router.get("/activity/day")
def activity_day(request: Request, day: IsoDate, source: str | None = SourceQuery(),
                 after: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"), limit: int = Query(50, ge=1, le=100),
                 subject: str | None = Depends(resolve_subject)):
    """Ring values of the day with goals, and the reported workouts (paged)."""
    return _read(request, subject, lambda conn: activity.day_detail(conn, subject, day, source, after, limit),
                 lambda: {"day": day, "source_key": None, "summaries": [], "workouts": []})


def _workout_read(request, subject, action):
    def run(conn):
        found = action(conn)
        if found is None:
            raise ApiError(404, "workout_not_found", "No such workout.")
        return found

    def empty():
        raise ApiError(404, "workout_not_found", "No such workout.")
    return _read(request, subject, run, empty)


@read_router.get("/activity/workout")
def activity_workout(request: Request, source: str = KeyQuery(), workout: str = KeyQuery(),
                     subject: str | None = Depends(resolve_subject)):
    """One workout with its summary values, raw source values and its source record."""
    return _workout_read(request, subject, lambda conn: activity.workout(conn, subject, source, workout))


@read_router.get("/activity/workout-heart-rate")
def activity_workout_heart_rate(request: Request, source: str = KeyQuery(), workout: str = KeyQuery(),
                                subject: str | None = Depends(resolve_subject)):
    """The workout's heart-rate track (≤ 5000 samples), average and maximum pulse."""
    return _workout_read(request, subject, lambda conn: activity.workout_heart_rate(conn, subject, source, workout))


# ---- Chart views ----------------------------------------------------------------------------

@read_router.get("/{metric}/view")
def chart_view(request: Request, metric: Literal["sleep", "weight", "bp", "heart-rate", "spo2", "activity", "body"] =
               Path(...), window: Literal["day", "week", "month", "year", "3y", "10y"] = Query(...),
               anchor: IsoDate = Query(...), source: str | None = SourceQuery(),
               activity_metric: ActivityMetric = Query("move"),
               measurement: Measurement = Query("body_composition.fat_percentage"),
               subject: str | None = Depends(resolve_subject)):
    """Everything one chart needs in one response: bounds, series at the window's
    resolution, sources, extent, goals/reference and the window's extra parts."""
    return _read(request, subject, lambda conn: views.view(conn, subject, metric, window, anchor, source,
                                                           activity_metric, measurement),
                 lambda: {"metric": metric, "window": window, "anchor": anchor, "series": None, "day": None})
