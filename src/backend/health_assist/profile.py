"""The subject profile, shared by clinical and wellbeing views (wellbeing.md §4).

A profile belongs to one subject and is made of:

| Part            | Stored in                          | Current value                                          |
|-----------------|------------------------------------|--------------------------------------------------------|
| display name    | ``health.subjects.display_name``   | the column                                             |
| home time zone  | ``health.subjects.home_timezone``  | the column (IANA name)                                 |
| birth date      | ``profile.entries`` kind birth_date | latest revision; NULL means cleared                   |
| height          | ``profile.entries`` kind height    | greatest effective_date <= today, then latest revision |
| muscle mass     | ``profile.muscle_mass_entries``    | per day the latest revision; "latest" = newest day with a value |
| activity goals  | ``profile.activity_goal_entries``  | latest revision, else ``DEFAULT_ACTIVITY_GOALS``       |

"Today" is the current date in the subject's home time zone, computed by the database.

Writes go through the SECURITY DEFINER functions of the baseline with optimistic
concurrency: the caller passes the revision it last saw for that table ("expected").
The functions answer ``invalid`` (-> ``ProfileInvalid``), ``conflict`` with the current
revision (-> ``ProfileConflict``) or ``saved`` with the new revision. Revisions are per
table and per subject, so a height edit conflicts with a concurrent birth-date edit but
not with a goal edit.

Every function takes an open connection, so the web app (pooled connections) and the
CLI (direct connections) share the same code. Reads need ``health_web_read`` (or any
login with SELECT on ``health.subjects`` and ``profile``); writes need ``health_web_write``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

import psycopg

# The only place the activity goal defaults are defined (used when no goal entry exists).
DEFAULT_ACTIVITY_GOALS = {"move_kcal": 230, "steps": 10000}

HISTORY_PAGE_DEFAULT = 50
HISTORY_PAGE_MAX = 100
MAX_REVISION = 9223372036854775807

HistoryTable = Literal["entries", "muscle_mass", "activity_goals"]

# table name -> (SQL table, columns returned in history rows)
_TABLES: dict[str, tuple[str, str]] = {
    "entries": ("profile.entries",
                "revision, kind, birth_date, height_cm, effective_date, recorded_at, recorded_by"),
    "muscle_mass": ("profile.muscle_mass_entries",
                    "revision, measured_day, mass_kg, recorded_at, recorded_by"),
    "activity_goals": ("profile.activity_goal_entries",
                       "revision, move_kcal, steps, recorded_at, recorded_by"),
}
HISTORY_TABLES: tuple[str, ...] = tuple(_TABLES)

_SUBJECT_COLUMNS = "subject_key, display_name, is_default, home_timezone"


class ProfileError(Exception):
    """Base class of profile write failures."""


class SubjectNotFound(ProfileError):
    """The subject does not exist."""


class ProfileInvalid(ProfileError):
    """The write function rejected the values (range, date, kind combination)."""


class ProfileConflict(ProfileError):
    """Someone else wrote to the same table since ``expected``; nothing was written."""

    def __init__(self, current_revision: int):
        super().__init__(f"profile changed; current revision {current_revision}")
        self.current_revision = current_revision


class InvalidTimezone(ProfileError):
    """The name is not an IANA time zone known to the database."""


@dataclass(frozen=True)
class Saved:
    revision: int


# ---- Pure helpers ---------------------------------------------------------------------------

def age_on(birth: date, today: date) -> int | None:
    """Completed years on ``today``. A 29 February birthday counts as reached on 1 March
    in non-leap years. None when ``birth`` lies after ``today``."""
    if birth > today:
        return None
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


def _number(value: Decimal | None) -> float | int | None:
    """NUMERIC values as JSON numbers (whole numbers without a fraction)."""
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


# ---- Reads ----------------------------------------------------------------------------------

def _begin_read(conn: psycopg.Connection) -> None:
    """One snapshot for all statements of a read (must be the first statement)."""
    if not conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL statement_timeout = '5s'")


def subject(conn: psycopg.Connection, subject_key: str) -> dict | None:
    """The subject row with ``today`` (date in its home time zone), or None."""
    return conn.execute(
        f"SELECT {_SUBJECT_COLUMNS}, (now() AT TIME ZONE home_timezone)::date AS today "
        "FROM health.subjects WHERE subject_key = %s", (subject_key,)).fetchone()


def default_subject(conn: psycopg.Connection) -> str | None:
    row = conn.execute("SELECT subject_key FROM health.subjects WHERE is_default").fetchone()
    return row["subject_key"] if row else None


def current_revision(conn: psycopg.Connection, subject_key: str, table: HistoryTable) -> int:
    """The subject's newest revision in one profile table (0 when it has none): the value
    to pass as ``expected`` for the next write to that table."""
    sql_table = _TABLES[table][0]
    row = conn.execute(f"SELECT COALESCE(max(revision), 0) AS revision FROM {sql_table} WHERE subject_key = %s",
                       (subject_key,)).fetchone()
    return int(row["revision"])


def _activity_goals(conn, subject_key: str) -> dict:
    row = conn.execute(
        "SELECT revision, move_kcal, steps, recorded_at, recorded_by FROM profile.activity_goal_entries "
        "WHERE subject_key = %s ORDER BY revision DESC LIMIT 1", (subject_key,)).fetchone()
    if row is None:
        return {"revision": 0, **DEFAULT_ACTIVITY_GOALS, "is_default": True, "recorded_at": None, "recorded_by": None}
    return {"revision": row["revision"], "move_kcal": row["move_kcal"], "steps": row["steps"], "is_default": False,
            "recorded_at": row["recorded_at"], "recorded_by": row["recorded_by"]}


def _muscle_mass_entry(row) -> dict | None:
    if row is None:
        return None
    return {"measured_day": row["measured_day"], "mass_kg": _number(row["mass_kg"]), "revision": row["revision"],
            "recorded_at": row["recorded_at"], "recorded_by": row["recorded_by"]}


def _latest_muscle_mass(conn, subject_key: str) -> dict | None:
    """The newest day whose current value (latest revision of that day) is not cleared."""
    row = conn.execute(
        """SELECT measured_day, mass_kg, revision, recorded_at, recorded_by FROM (
               SELECT DISTINCT ON (measured_day) measured_day, mass_kg, revision, recorded_at, recorded_by
                 FROM profile.muscle_mass_entries WHERE subject_key = %s
                ORDER BY measured_day DESC, revision DESC) per_day
            WHERE mass_kg IS NOT NULL ORDER BY measured_day DESC LIMIT 1""", (subject_key,)).fetchone()
    return _muscle_mass_entry(row)


def empty_profile() -> dict:
    """The profile shape when there is no subject (schema not initialized)."""
    return {"subject": None, "display_name": None, "is_default": None, "home_timezone": None, "today": None,
            "revision": 0, "birth_date": None, "height": None,
            "muscle_mass": {"revision": 0, "latest": None},
            "activity_goals": {"revision": 0, **DEFAULT_ACTIVITY_GOALS, "is_default": True,
                               "recorded_at": None, "recorded_by": None}}


def read_profile(conn: psycopg.Connection, subject_key: str) -> dict:
    """The current profile of a subject. Raises SubjectNotFound.

    ``revision`` is the expected revision for ``add_entry`` (birth date and height);
    ``muscle_mass.revision`` and ``activity_goals.revision`` are those of their tables.
    ``birth_date``/``height`` are null when never set; their value is null when cleared.
    """
    _begin_read(conn)
    row = subject(conn, subject_key)
    if row is None:
        raise SubjectNotFound(subject_key)
    today = row["today"]
    birth = conn.execute(
        "SELECT birth_date, revision, recorded_at, recorded_by FROM profile.entries "
        "WHERE subject_key = %s AND kind = 'birth_date' ORDER BY revision DESC LIMIT 1", (subject_key,)).fetchone()
    height = conn.execute(
        "SELECT height_cm, effective_date, revision, recorded_at, recorded_by FROM profile.entries "
        "WHERE subject_key = %s AND kind = 'height' AND effective_date <= %s "
        "ORDER BY effective_date DESC, revision DESC LIMIT 1", (subject_key, today)).fetchone()
    return {
        "subject": row["subject_key"],
        "display_name": row["display_name"],
        "is_default": row["is_default"],
        "home_timezone": row["home_timezone"],
        "today": today,
        "revision": current_revision(conn, subject_key, "entries"),
        "birth_date": None if birth is None else {
            "value": birth["birth_date"],
            "age_years": age_on(birth["birth_date"], today) if birth["birth_date"] else None,
            "revision": birth["revision"], "recorded_at": birth["recorded_at"], "recorded_by": birth["recorded_by"]},
        "height": None if height is None else {
            "height_cm": _number(height["height_cm"]), "effective_date": height["effective_date"],
            "revision": height["revision"], "recorded_at": height["recorded_at"], "recorded_by": height["recorded_by"]},
        "muscle_mass": {"revision": current_revision(conn, subject_key, "muscle_mass"),
                        "latest": _latest_muscle_mass(conn, subject_key)},
        "activity_goals": _activity_goals(conn, subject_key),
    }


def read_activity_goals(conn: psycopg.Connection, subject_key: str) -> dict:
    """Current goals: ``{revision, move_kcal, steps, is_default, recorded_at, recorded_by}``."""
    _begin_read(conn)
    return _activity_goals(conn, subject_key)


def read_muscle_mass(conn: psycopg.Connection, subject_key: str, day: date | None) -> dict:
    """``{revision, day, entry}``: the value for ``day`` (latest revision of that day; its
    ``mass_kg`` is null when cleared), or without ``day`` the latest recorded value."""
    _begin_read(conn)
    revision = current_revision(conn, subject_key, "muscle_mass")
    if day is None:
        return {"revision": revision, "day": None, "entry": _latest_muscle_mass(conn, subject_key)}
    row = conn.execute(
        "SELECT measured_day, mass_kg, revision, recorded_at, recorded_by FROM profile.muscle_mass_entries "
        "WHERE subject_key = %s AND measured_day = %s ORDER BY revision DESC LIMIT 1", (subject_key, day)).fetchone()
    return {"revision": revision, "day": day, "entry": _muscle_mass_entry(row)}


def read_history(conn: psycopg.Connection, subject_key: str, table: HistoryTable = "entries",
                 before: int | None = None, limit: int = HISTORY_PAGE_DEFAULT) -> dict:
    """One page of a table's revisions, newest first.

    ``{table, revision, items, next_cursor}``: pass ``next_cursor`` as ``before`` for the
    next page; it is null on the last page. ``revision`` is the table's current revision.
    """
    if table not in _TABLES:
        raise ValueError(f"unknown profile table {table}")
    if not 1 <= limit <= HISTORY_PAGE_MAX:
        raise ValueError("limit out of range")
    if before is not None and not 1 <= before <= MAX_REVISION:
        raise ValueError("cursor out of range")
    sql_table, columns = _TABLES[table]
    _begin_read(conn)
    rows = conn.execute(
        f"SELECT {columns} FROM {sql_table} WHERE subject_key = %s AND (%s::bigint IS NULL OR revision < %s) "
        "ORDER BY revision DESC LIMIT %s", (subject_key, before, before, limit + 1)).fetchall()
    items = [{key: (_number(value) if isinstance(value, Decimal) else value) for key, value in row.items()}
             for row in rows[:limit]]
    return {"table": table, "revision": current_revision(conn, subject_key, table), "items": items,
            "next_cursor": items[-1]["revision"] if len(rows) > limit else None}


# ---- Writes ---------------------------------------------------------------------------------

def _result(row) -> Saved:
    status, revision = row["status"], row["revision"]
    if status == "saved":
        return Saved(int(revision))
    if status == "conflict":
        raise ProfileConflict(int(revision))
    raise ProfileInvalid(status)


def add_entry(conn: psycopg.Connection, subject_key: str, kind: Literal["birth_date", "height"], *,
              birth_date: date | None = None, height_cm: Decimal | None = None,
              effective_date: date | None = None, expected: int, actor: str) -> Saved:
    """Record a birth date (None clears it) or a height from ``effective_date`` (None height
    marks it unknown from that date)."""
    row = conn.execute("SELECT status, revision FROM profile.add_entry(%s, %s, %s, %s, %s, %s, %s)",
                       (subject_key, kind, birth_date, height_cm, effective_date, expected, actor)).fetchone()
    return _result(row)


def add_muscle_mass(conn: psycopg.Connection, subject_key: str, day: date, mass_kg: Decimal | None, *,
                    expected: int, actor: str) -> Saved:
    """Record the muscle mass of a day (None clears that day)."""
    row = conn.execute("SELECT status, revision FROM profile.add_muscle_mass(%s, %s, %s, %s, %s)",
                       (subject_key, day, mass_kg, expected, actor)).fetchone()
    return _result(row)


def add_activity_goals(conn: psycopg.Connection, subject_key: str, move_kcal: int, steps: int, *,
                       expected: int, actor: str) -> Saved:
    """Set the daily move (kcal) and step goals; they apply to all dates."""
    row = conn.execute("SELECT status, revision FROM profile.add_activity_goals(%s, %s, %s, %s, %s)",
                       (subject_key, move_kcal, steps, expected, actor)).fetchone()
    return _result(row)


def set_home_timezone(conn: psycopg.Connection, subject_key: str, timezone: str, *, actor: str) -> dict:
    """Change the subject's home time zone through ``health.update_subject`` (which checks
    the name against the database's IANA zone list). Not revisioned: the last write wins.
    Raises SubjectNotFound or InvalidTimezone. Derived wellbeing stats are not recomputed."""
    if subject(conn, subject_key) is None:
        raise SubjectNotFound(subject_key)
    try:
        with conn.transaction():  # savepoint: a rejected name leaves the connection usable
            return conn.execute(f"SELECT {_SUBJECT_COLUMNS} FROM health.update_subject(%s, NULL, %s, %s)",
                                (subject_key, timezone, actor)).fetchone()
    except psycopg.errors.InvalidParameterValue:  # 22023: the only remaining reason is the zone
        raise InvalidTimezone(timezone) from None
