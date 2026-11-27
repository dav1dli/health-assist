"""Profile routes: birth date, height, muscle mass, activity goals and home time zone.

| Method | Path                           | Role   | Body / query                                              |
|--------|--------------------------------|--------|-----------------------------------------------------------|
| GET    | /api/profile                   | reader | current profile                                           |
| GET    | /api/profile/history           | reader | `table=entries\\|muscle_mass\\|activity_goals`, `before`, `limit` |
| POST   | /api/profile/entries           | user   | birth date or height entry, `expected_revision`           |
| GET    | /api/profile/activity-goals    | reader | current goals (defaults when unset)                       |
| POST   | /api/profile/activity-goals    | user   | `move_kcal`, `steps`, `expected_revision`                 |
| GET    | /api/profile/muscle-mass       | reader | `day` (optional; latest value without it)                 |
| POST   | /api/profile/muscle-mass       | user   | `day`, `mass_kg` (null clears), `expected_revision`       |
| PUT    | /api/profile/timezone          | user   | `home_timezone`                                           |

The subject comes from the caller (admins: ``?subject=``, else the default subject),
never from the body; the actor is the verified identity (``google:<email>`` /
``local:<name>``). Bodies reject unknown fields. Outcomes of writes:

* malformed body or parameters: 422 ``invalid_request``;
* values the database function rejects (out of range, future date, wrong combination):
  400 ``invalid_profile_entry`` (time zone: 400 ``invalid_timezone``);
* stale ``expected_revision``: 409 ``profile_conflict`` with ``revision`` = the current one;
* saved: 200 ``{"status": "saved", "revision": n}``.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Union

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from ... import profile
from ...db import SCHEMA_MISSING_SQLSTATES
from ..authorization import Caller, current_caller, require, resolve_subject
from ..errors import ApiError, schema_not_initialized

read_router = APIRouter(prefix="/api/profile", dependencies=[require("reader")], tags=["profile"])
write_router = APIRouter(prefix="/api/profile", dependencies=[require("user")], tags=["profile"])


# ---- Request models -------------------------------------------------------------------------

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _iso_date(value):
    """Dates only as 'YYYY-MM-DD' strings (no timestamps or other forms)."""
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        return value
    raise ValueError("expected a YYYY-MM-DD date")


IsoDate = Annotated[date, BeforeValidator(_iso_date)]
Revision = Annotated[int, Field(strict=True, ge=0, le=profile.MAX_REVISION)]
# Type-level bounds only; the database function decides the allowed range (-> 400).
Measurement = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=12)]
SmallInt = Annotated[int, Field(strict=True, ge=-2147483648, le=2147483647)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BirthDateEntry(_Body):
    kind: Literal["birth_date"]
    birth_date: IsoDate | None = Field(description="null clears the birth date")
    expected_revision: Revision


class HeightEntry(_Body):
    kind: Literal["height"]
    height_cm: Measurement | None = Field(description="null marks the height unknown from effective_date")
    effective_date: IsoDate
    expected_revision: Revision


ProfileEntry = Annotated[Union[BirthDateEntry, HeightEntry], Field(discriminator="kind")]


class ActivityGoalsEntry(_Body):
    move_kcal: SmallInt
    steps: SmallInt
    expected_revision: Revision


class MuscleMassEntry(_Body):
    day: IsoDate
    mass_kg: Measurement | None = Field(description="null clears the value of that day")
    expected_revision: Revision


class TimezoneChange(_Body):
    home_timezone: str = Field(min_length=1, max_length=64)


# ---- Helpers --------------------------------------------------------------------------------

def _read(request: Request, subject_key: str | None, action, empty):
    """Run a read on the read-only login; ``empty`` when the schema is not initialized."""
    if subject_key is None:
        return empty()
    try:
        with request.app.state.database.connection("web_read") as conn:
            return action(conn)
    except profile.SubjectNotFound:
        raise ApiError(404, "subject_not_found", "No such subject.") from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return empty()
        raise


def _write(request: Request, subject_key: str | None, action):
    """Run a write on the writer login and map the outcome to a response or ApiError."""
    if subject_key is None:
        raise schema_not_initialized()
    try:
        with request.app.state.database.connection("web_write") as conn:
            result = action(conn)
    except profile.ProfileConflict as exc:
        raise ApiError(409, "profile_conflict", "The profile changed since it was read. Reload and try again.",
                       extra={"revision": exc.current_revision}) from None
    except profile.ProfileInvalid:
        raise ApiError(400, "invalid_profile_entry", "The profile entry is not valid.") from None
    except profile.InvalidTimezone:
        raise ApiError(400, "invalid_timezone", "Unknown time zone. Use an IANA name such as Europe/Berlin.") from None
    except profile.SubjectNotFound:
        raise ApiError(404, "subject_not_found", "No such subject.") from None
    if isinstance(result, profile.Saved):
        return {"status": "saved", "revision": result.revision}
    return result


def _empty_history(table: str):
    return lambda: {"table": table, "revision": 0, "items": [], "next_cursor": None}


def _empty_goals():
    return profile.empty_profile()["activity_goals"]


# ---- Reads ----------------------------------------------------------------------------------

@read_router.get("")
def get_profile(request: Request, subject: str | None = Depends(resolve_subject)):
    """Current profile: subject, display name, home time zone, birth date and age,
    height effective today, latest muscle mass, activity goals."""
    return _read(request, subject, lambda conn: profile.read_profile(conn, subject), profile.empty_profile)


@read_router.get("/history")
def get_history(
    request: Request,
    subject: str | None = Depends(resolve_subject),
    table: Literal["entries", "muscle_mass", "activity_goals"] = Query("entries"),
    before: int | None = Query(None, ge=1, le=profile.MAX_REVISION),
    limit: int = Query(profile.HISTORY_PAGE_DEFAULT, ge=1, le=profile.HISTORY_PAGE_MAX),
):
    """Revisions of one profile table, newest first; ``next_cursor`` pages further."""
    return _read(request, subject, lambda conn: profile.read_history(conn, subject, table, before, limit),
                 _empty_history(table))


@read_router.get("/activity-goals")
def get_activity_goals(request: Request, subject: str | None = Depends(resolve_subject)):
    """``{revision, move_kcal, steps, is_default, recorded_at, recorded_by}``."""
    return _read(request, subject, lambda conn: profile.read_activity_goals(conn, subject), _empty_goals)


@read_router.get("/muscle-mass")
def get_muscle_mass(
    request: Request,
    subject: str | None = Depends(resolve_subject),
    day: IsoDate | None = Query(None, description="YYYY-MM-DD; without it the latest recorded value"),
):
    """``{revision, day, entry}``."""
    return _read(request, subject, lambda conn: profile.read_muscle_mass(conn, subject, day),
                 lambda: {"revision": 0, "day": day, "entry": None})


# ---- Writes ---------------------------------------------------------------------------------

@write_router.post("/entries")
def post_entry(body: ProfileEntry, request: Request, subject: str | None = Depends(resolve_subject),
               caller: Caller = Depends(current_caller)):
    """Record a birth date or a height (null values clear)."""
    if isinstance(body, BirthDateEntry):
        values = {"birth_date": body.birth_date}
    else:
        values = {"height_cm": body.height_cm, "effective_date": body.effective_date}
    return _write(request, subject, lambda conn: profile.add_entry(
        conn, subject, body.kind, **values, expected=body.expected_revision, actor=caller.identity.key))


@write_router.post("/activity-goals")
def post_activity_goals(body: ActivityGoalsEntry, request: Request, subject: str | None = Depends(resolve_subject),
                        caller: Caller = Depends(current_caller)):
    """Set the daily move and step goals."""
    return _write(request, subject, lambda conn: profile.add_activity_goals(
        conn, subject, body.move_kcal, body.steps, expected=body.expected_revision, actor=caller.identity.key))


@write_router.post("/muscle-mass")
def post_muscle_mass(body: MuscleMassEntry, request: Request, subject: str | None = Depends(resolve_subject),
                     caller: Caller = Depends(current_caller)):
    """Record or clear the muscle mass of one day."""
    return _write(request, subject, lambda conn: profile.add_muscle_mass(
        conn, subject, body.day, body.mass_kg, expected=body.expected_revision, actor=caller.identity.key))


@write_router.put("/timezone")
def put_timezone(body: TimezoneChange, request: Request, subject: str | None = Depends(resolve_subject),
                 caller: Caller = Depends(current_caller)):
    """Change the home time zone: ``{subject_key, display_name, is_default, home_timezone}``."""
    return _write(request, subject, lambda conn: profile.set_home_timezone(
        conn, subject, body.home_timezone, actor=caller.identity.key))
