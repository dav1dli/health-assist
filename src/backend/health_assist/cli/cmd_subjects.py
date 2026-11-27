"""``subjects`` group: list and administer subjects through the SQL functions."""

from __future__ import annotations

from .. import db
from .actor import local_actor
from .registry import Command, no_arguments

SUBJECT_COLUMNS = "subject_key, display_name, is_default, home_timezone"


def _list(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-subjects") as conn:
        rows = conn.execute(f"SELECT {SUBJECT_COLUMNS} FROM health.subjects ORDER BY subject_key").fetchall()
    print_subjects(rows)
    return 0


def print_subjects(rows) -> None:
    print(f"{'KEY':<24} {'DEFAULT':<7} {'TIMEZONE':<24} DISPLAY NAME")
    for row in rows:
        print(f"{row['subject_key']:<24} {'yes' if row['is_default'] else '':<7} "
              f"{row['home_timezone']:<24} {row['display_name']}")


def _call(settings, function: str, *params) -> None:
    """Call one health.* subject function as health_web_write and print the result row."""
    placeholders = ", ".join(["%s"] * (len(params) + 1))
    with db.connect(settings, "web_write", application="cli-subjects") as conn:
        row = conn.execute(f"SELECT {SUBJECT_COLUMNS} FROM health.{function}({placeholders})",
                           (*params, local_actor())).fetchone()
    print_subjects([row])


def _create(args, settings) -> int:
    _call(settings, "create_subject", args.key, args.name, args.timezone)
    return 0


def _set_default(args, settings) -> int:
    _call(settings, "set_default_subject", args.key)
    return 0


def _rename(args, settings) -> int:
    _call(settings, "update_subject", args.key, args.name, None)
    return 0


def _set_timezone(args, settings) -> int:
    _call(settings, "update_subject", args.key, None, args.timezone)
    return 0


def _key(parser):
    parser.add_argument("key", help="subject key: lower-case letters, digits, '-' and '_' (max 63)")


def _create_arguments(parser):
    _key(parser)
    parser.add_argument("--name", required=True, help="display name (1-200 characters)")
    parser.add_argument("--timezone", default="UTC", help="IANA home time zone (default: UTC)")


def _rename_arguments(parser):
    _key(parser)
    parser.add_argument("name", help="new display name (1-200 characters)")


def _timezone_arguments(parser):
    _key(parser)
    parser.add_argument("timezone", help="IANA time zone name, e.g. Europe/Berlin")


_AUDIT = "The change is recorded with the actor local:<operating-system user>."

COMMANDS = (
    Command(
        group="subjects", name="list",
        summary="List subjects (people whose data is stored).",
        description="Prints every subject with its key, whether it is the default, its home time zone and "
                    "its display name.",
        login="health_web_read", changes_data=False,
        examples=("health-assist subjects list",),
        arguments=no_arguments, run=_list,
    ),
    Command(
        group="subjects", name="create",
        summary="Create a subject (never the default; see set-default).",
        description="Creates a subject through health.create_subject(). The key is permanent; the display "
                    "name and time zone can be changed later. " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist subjects create alex --name 'Alex' --timezone Europe/Berlin",),
        arguments=_create_arguments, run=_create,
    ),
    Command(
        group="subjects", name="set-default",
        summary="Make a subject the default subject.",
        description="Calls health.set_default_subject(): the subject becomes the default (used whenever no "
                    "subject is chosen, e.g. for admins and bundle loads) and the previous default is "
                    "cleared in the same transaction. " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist subjects set-default alex",),
        arguments=_key, run=_set_default,
    ),
    Command(
        group="subjects", name="rename",
        summary="Change a subject's display name.",
        description="Calls health.update_subject() with a new display name; the key does not change. " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist subjects rename default 'Sam'",),
        arguments=_rename_arguments, run=_rename,
    ),
    Command(
        group="subjects", name="set-timezone",
        summary="Change a subject's home time zone.",
        description="Calls health.update_subject() with a new IANA home time zone, which wellbeing views use "
                    "when a device record has no UTC offset. Stats already derived are not recomputed. " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist subjects set-timezone default Europe/Berlin",),
        arguments=_timezone_arguments, run=_set_timezone,
    ),
)
