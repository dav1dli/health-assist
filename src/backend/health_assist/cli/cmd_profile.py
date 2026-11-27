"""``profile`` group: read and edit a subject's profile (health_assist/profile.py).

Reads use ``health_web_read``; writes use ``health_web_write`` and the same SQL functions
as the web app, with the actor ``local:<os user>``.
"""

from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal, InvalidOperation

from .. import db, profile
from .actor import local_actor
from .registry import CliError, Command

_TABLE_CHOICES = {"entries": "entries", "muscle-mass": "muscle_mass", "activity-goals": "activity_goals"}


# ---- Argument types -------------------------------------------------------------------------

def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")
    return parsed


def _decimal(value: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if not parsed.is_finite():
        raise argparse.ArgumentTypeError(f"not a number: {value!r}")
    return parsed


def _revision(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a revision number: {value!r}") from None
    if not 0 <= parsed <= profile.MAX_REVISION:
        raise argparse.ArgumentTypeError(f"revision out of range: {value!r}")
    return parsed


def _page_size(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        parsed = 0
    if not 1 <= parsed <= profile.HISTORY_PAGE_MAX:
        raise argparse.ArgumentTypeError(f"page size must be 1-{profile.HISTORY_PAGE_MAX}: {value!r}")
    return parsed


def _subject_option(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject key (default: the default subject)")


def _expected_option(parser):
    parser.add_argument("--expected-revision", type=_revision, metavar="N",
                        help="revision you last saw (from `profile show`); without it the current revision is "
                             "read first, so the write applies to whatever is current")


# ---- Shared steps ---------------------------------------------------------------------------

def _resolve_subject(conn, requested: str | None) -> str:
    if requested is None:
        key = profile.default_subject(conn)
        if key is None:
            raise CliError("no default subject; is the schema applied? (health-assist db status)")
        return key
    if profile.subject(conn, requested) is None:
        raise CliError(f"unknown subject {requested!r} (see health-assist subjects list)")
    return requested


def _write(args, settings, table: str, action) -> int:
    """Resolve subject and expected revision, run ``action(conn, subject, expected)``, report."""
    with db.connect(settings, "web_write", application="cli-profile") as conn:
        subject_key = _resolve_subject(conn, args.subject)
        expected = getattr(args, "expected_revision", None)
        if expected is None and table:
            expected = profile.current_revision(conn, subject_key, table)
            print(f"expected revision not given; using the current revision {expected}")
        try:
            result = action(conn, subject_key, expected)
        except profile.ProfileConflict as exc:
            raise CliError(f"conflict: the profile of {subject_key} changed since revision {expected}; "
                           f"the current revision is {exc.current_revision}. Nothing was saved. Check "
                           f"`health-assist profile show` and retry.") from None
        except profile.ProfileInvalid:
            raise CliError("invalid entry: the database rejected the values (range, future date or "
                           "combination). Nothing was saved.") from None
        except profile.InvalidTimezone:
            raise CliError(f"unknown time zone {args.timezone!r}; use an IANA name such as Europe/Berlin") from None
    if isinstance(result, profile.Saved):
        print(f"saved: subject {subject_key}, revision {result.revision}")
    else:
        print(f"saved: subject {subject_key}, home time zone {result['home_timezone']}")
    return 0


def _db_today(conn) -> date:
    return conn.execute("SELECT CURRENT_DATE AS today").fetchone()["today"]


# ---- Commands -------------------------------------------------------------------------------

def _value(value, unit: str = "") -> str:
    if value is None:
        return "(cleared)"
    return f"{value}{unit}"


def _show(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-profile") as conn:
        subject_key = _resolve_subject(conn, args.subject)
        data = profile.read_profile(conn, subject_key)
    birth, height = data["birth_date"], data["height"]
    mass, goals = data["muscle_mass"], data["activity_goals"]
    lines = [
        f"subject:          {data['subject']}{' (default)' if data['is_default'] else ''}",
        f"display name:     {data['display_name']}",
        f"home time zone:   {data['home_timezone']} (today: {data['today']})",
        "birth date:       " + ("not set" if birth is None else _value(birth["value"]) + (
            f", age {birth['age_years']}" if birth["age_years"] is not None else "")),
        "height:           " + ("not set" if height is None else
                                f"{_value(height['height_cm'], ' cm')} from {height['effective_date']}"),
        "muscle mass:      " + ("not set" if mass["latest"] is None else
                                f"{mass['latest']['mass_kg']} kg on {mass['latest']['measured_day']}"),
        f"activity goals:   move {goals['move_kcal']} kcal, {goals['steps']} steps"
        + (" (defaults)" if goals["is_default"] else ""),
        f"revisions:        entries {data['revision']}, muscle mass {mass['revision']}, "
        f"activity goals {goals['revision']}",
    ]
    print("\n".join(lines))
    return 0


def _show_arguments(parser):
    _subject_option(parser)


def _history(args, settings) -> int:
    table = _TABLE_CHOICES[args.table]
    with db.connect(settings, "web_read", application="cli-profile") as conn:
        subject_key = _resolve_subject(conn, args.subject)
        page = profile.read_history(conn, subject_key, table, args.before, args.limit)
    print(f"{'REVISION':>8}  {'RECORDED AT':<25} {'RECORDED BY':<30} ENTRY")
    for item in page["items"]:
        if table == "entries" and item["kind"] == "birth_date":
            text = f"birth date {_value(item['birth_date'])}"
        elif table == "entries":
            text = f"height {_value(item['height_cm'], ' cm')} from {item['effective_date']}"
        elif table == "muscle_mass":
            text = f"muscle mass {_value(item['mass_kg'], ' kg')} on {item['measured_day']}"
        else:
            text = f"goals move {item['move_kcal']} kcal, {item['steps']} steps"
        print(f"{item['revision']:>8}  {item['recorded_at'].isoformat(timespec='seconds'):<25} "
              f"{item['recorded_by']:<30} {text}")
    if page["next_cursor"] is not None:
        print(f"more: --before {page['next_cursor']}")
    return 0


def _history_arguments(parser):
    _subject_option(parser)
    parser.add_argument("--table", choices=tuple(_TABLE_CHOICES), default="entries",
                        help="which history: birth date/height entries (default), muscle-mass or activity-goals")
    parser.add_argument("--before", type=_revision, metavar="N", help="show revisions older than N (paging)")
    parser.add_argument("--limit", type=_page_size, default=profile.HISTORY_PAGE_DEFAULT, metavar="N",
                        help=f"rows per page, 1-{profile.HISTORY_PAGE_MAX}")


def _set_birth_date(args, settings) -> int:
    birth = None if args.clear else args.birth_date
    return _write(args, settings, "entries", lambda conn, subject_key, expected: profile.add_entry(
        conn, subject_key, "birth_date", birth_date=birth, expected=expected, actor=local_actor()))


def _set_birth_date_arguments(parser):
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("birth_date", nargs="?", type=_date, metavar="YYYY-MM-DD",
                       help="date of birth (1900-01-01 to today)")
    group.add_argument("--clear", action="store_true", help="clear the birth date instead")
    _subject_option(parser)
    _expected_option(parser)


def _set_height(args, settings) -> int:
    return _write(args, settings, "entries", lambda conn, subject_key, expected: profile.add_entry(
        conn, subject_key, "height", height_cm=args.height_cm, effective_date=args.effective_date or _db_today(conn),
        expected=expected, actor=local_actor()))


def _clear_height(args, settings) -> int:
    return _write(args, settings, "entries", lambda conn, subject_key, expected: profile.add_entry(
        conn, subject_key, "height", height_cm=None, effective_date=args.effective_date or _db_today(conn),
        expected=expected, actor=local_actor()))


def _effective_option(parser):
    parser.add_argument("--effective-date", type=_date, metavar="YYYY-MM-DD",
                        help="first day the entry applies (1900-01-01 to today; default: today)")


def _set_height_arguments(parser):
    parser.add_argument("height_cm", type=_decimal, metavar="CM", help="height in cm (0 < h <= 500, 2 decimals)")
    _effective_option(parser)
    _subject_option(parser)
    _expected_option(parser)


def _clear_height_arguments(parser):
    _effective_option(parser)
    _subject_option(parser)
    _expected_option(parser)


def _set_goals(args, settings) -> int:
    return _write(args, settings, "activity_goals", lambda conn, subject_key, expected: profile.add_activity_goals(
        conn, subject_key, args.move_kcal, args.steps, expected=expected, actor=local_actor()))


def _set_goals_arguments(parser):
    parser.add_argument("--move-kcal", type=int, required=True, metavar="KCAL", help="daily move goal, 1-10000 kcal")
    parser.add_argument("--steps", type=int, required=True, metavar="N", help="daily step goal, 1-100000")
    _subject_option(parser)
    _expected_option(parser)


def _set_muscle_mass(args, settings) -> int:
    mass = None if args.clear else args.mass_kg
    return _write(args, settings, "muscle_mass", lambda conn, subject_key, expected: profile.add_muscle_mass(
        conn, subject_key, args.day or _db_today(conn), mass, expected=expected, actor=local_actor()))


def _set_muscle_mass_arguments(parser):
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("mass_kg", nargs="?", type=_decimal, metavar="KG",
                       help="muscle mass in kg (0 < m <= 500, 2 decimals)")
    group.add_argument("--clear", action="store_true", help="clear the value of that day instead")
    parser.add_argument("--day", type=_date, metavar="YYYY-MM-DD", help="measurement day (default: today)")
    _subject_option(parser)
    _expected_option(parser)


def _set_timezone(args, settings) -> int:
    return _write(args, settings, "", lambda conn, subject_key, expected: profile.set_home_timezone(
        conn, subject_key, args.timezone, actor=local_actor()))


def _set_timezone_arguments(parser):
    parser.add_argument("timezone", help="IANA time zone name, e.g. Europe/Berlin")
    _subject_option(parser)


# ---- Table ----------------------------------------------------------------------------------

_SUBJECT = "--subject selects the subject (default: the default subject)."
_REVISIONS = ("Entries are never overwritten: each write adds a revision and the newest applies. Writes are "
              "checked against the revision you expect (--expected-revision, shown by `profile show`); if "
              "someone saved to the same table since, the command reports a conflict with the current revision, "
              "saves nothing and exits 1. Without --expected-revision the command reads the current revision "
              "first and says so, so it applies to whatever is current. The change is recorded with the actor "
              "local:<operating-system user>.")

COMMANDS = (
    Command(
        group="profile", name="show",
        summary="Show a subject's profile (birth date and age, height, muscle mass, goals, time zone).",
        description="Prints the current profile: display name, home time zone and today's date there, birth "
                    "date with the age in completed years, the height that applies today, the latest muscle "
                    "mass, the activity goals (marked when they are the defaults) and the current revision of "
                    "each profile table, which is what --expected-revision of the write commands refers to. "
                    + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist profile show", "health-assist profile show --subject alex"),
        arguments=_show_arguments, run=_show,
    ),
    Command(
        group="profile", name="history",
        summary="List profile revisions, newest first, with who recorded them.",
        description="Prints one page of revisions of a profile table: birth date and height entries (default), "
                    "muscle mass or activity goals, with the time and actor of each. When more rows exist the "
                    "last line gives the --before value for the next page. " + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist profile history", "health-assist profile history --table muscle-mass --limit 20",
                  "health-assist profile history --before 120"),
        arguments=_history_arguments, run=_history,
    ),
    Command(
        group="profile", name="set-birth-date",
        summary="Record or clear a subject's date of birth.",
        description="Adds a birth date entry (1900-01-01 to today) through profile.add_entry(); --clear records "
                    "that the birth date is unknown. The age shown in the app is computed from it. "
                    + _SUBJECT + " " + _REVISIONS,
        login="health_web_write", changes_data=True,
        examples=("health-assist profile set-birth-date 1980-02-29",
                  "health-assist profile set-birth-date --clear --expected-revision 4"),
        arguments=_set_birth_date_arguments, run=_set_birth_date,
    ),
    Command(
        group="profile", name="set-height",
        summary="Record a subject's height from an effective date.",
        description="Adds a height entry (cm, up to 2 decimals) that applies from --effective-date (default "
                    "today) until a later entry; for the same effective date the newest entry wins. Height and "
                    "birth date share one revision counter. " + _SUBJECT + " " + _REVISIONS,
        login="health_web_write", changes_data=True,
        examples=("health-assist profile set-height 178.5",
                  "health-assist profile set-height 176 --effective-date 2015-06-01 --expected-revision 3"),
        arguments=_set_height_arguments, run=_set_height,
    ),
    Command(
        group="profile", name="clear-height",
        summary="Mark a subject's height unknown from an effective date.",
        description="Adds a height entry without a value from --effective-date (default today), so no height "
                    "applies from that day until a later entry. Earlier entries stay in the history. "
                    + _SUBJECT + " " + _REVISIONS,
        login="health_web_write", changes_data=True,
        examples=("health-assist profile clear-height --effective-date 2024-01-01",),
        arguments=_clear_height_arguments, run=_clear_height,
    ),
    Command(
        group="profile", name="set-goals",
        summary="Set a subject's daily move (kcal) and step goals.",
        description="Adds an activity goal entry through profile.add_activity_goals(); the newest goals apply to "
                    "all dates and replace the defaults (" + f"{profile.DEFAULT_ACTIVITY_GOALS['move_kcal']} kcal, "
                    f"{profile.DEFAULT_ACTIVITY_GOALS['steps']} steps" + "). " + _SUBJECT + " " + _REVISIONS,
        login="health_web_write", changes_data=True,
        examples=("health-assist profile set-goals --move-kcal 400 --steps 8000",),
        arguments=_set_goals_arguments, run=_set_goals,
    ),
    Command(
        group="profile", name="set-muscle-mass",
        summary="Record or clear a subject's muscle mass for one day.",
        description="Adds a muscle mass entry (kg, up to 2 decimals) for --day (default today) through "
                    "profile.add_muscle_mass(); --clear removes the value of that day. The newest entry of a day "
                    "applies. Muscle mass is display only. " + _SUBJECT + " " + _REVISIONS,
        login="health_web_write", changes_data=True,
        examples=("health-assist profile set-muscle-mass 32.4 --day 2026-11-01",
                  "health-assist profile set-muscle-mass --clear --day 2026-11-01"),
        arguments=_set_muscle_mass_arguments, run=_set_muscle_mass,
    ),
    Command(
        group="profile", name="set-timezone",
        summary="Change a subject's home time zone (IANA name).",
        description="Calls health.update_subject(), which accepts only IANA names known to the database. The "
                    "home time zone defines 'today' for the profile and is the fallback for wellbeing records "
                    "without a UTC offset. It is not revisioned: the last change wins. Stats already derived "
                    "are not recomputed. " + _SUBJECT + " The change is recorded with the actor "
                    "local:<operating-system user>.",
        login="health_web_write", changes_data=True,
        examples=("health-assist profile set-timezone Europe/Berlin",
                  "health-assist profile set-timezone America/New_York --subject alex"),
        arguments=_set_timezone_arguments, run=_set_timezone,
    ),
)
