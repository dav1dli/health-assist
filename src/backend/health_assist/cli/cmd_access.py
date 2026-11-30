"""``access`` group: Google accounts allowed to use the web app (``access.principals``) and
Telegram users linked for intake (``access.chat_links``).

The local administrator (Basic Auth listener) is not stored; it is always admin.
Principals are never deleted: ``revoke`` disables the row, and every change is audited
in ``access.principal_events`` by the SQL functions.
"""

from __future__ import annotations

import argparse

from .. import access, db
from .actor import local_actor
from .registry import CliError, Command

PRINCIPAL_COLUMNS = "id, auth_method, identity, role, subject_key, enabled"


def print_principals(rows) -> None:
    print(f"{'ID':>4} {'METHOD':<7} {'ROLE':<7} {'SUBJECT':<16} {'ENABLED':<7} IDENTITY")
    for row in rows:
        print(f"{row['id']:>4} {row['auth_method']:<7} {row['role']:<7} {row['subject_key'] or '(all)':<16} "
              f"{'yes' if row['enabled'] else 'no':<7} {row['identity']}")


def _list(args, settings) -> int:
    query = f"SELECT {PRINCIPAL_COLUMNS} FROM access.principals"
    if not args.all:
        query += " WHERE enabled"
    with db.connect(settings, "web_read", application="cli-access") as conn:
        rows = conn.execute(query + " ORDER BY identity").fetchall()
    print_principals(rows)
    return 0


def _find(conn, email: str):
    return conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.principals "
                        "WHERE auth_method = 'google' AND identity = lower(btrim(%s))", (email,)).fetchone()


def _grant(args, settings) -> int:
    if (args.role == "admin") != (args.subject is None):
        raise CliError("admin is granted without --subject (all subjects); user and reader need --subject")
    with db.connect(settings, "web_write", application="cli-access") as conn:
        existing = _find(conn, args.email)
        if existing is None:
            row = conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.create_principal(%s, %s, %s, %s, %s)",
                               ("google", args.email, args.role, args.subject, local_actor())).fetchone()
        else:
            row = conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.update_principal(%s, %s, %s, true, %s)",
                               (existing["id"], args.role, args.subject, local_actor())).fetchone()
    print_principals([row])
    print("changes apply to running web apps within HEALTH_PRINCIPAL_CACHE_SECONDS")
    return 0


def _revoke(args, settings) -> int:
    with db.connect(settings, "web_write", application="cli-access") as conn:
        existing = _find(conn, args.email)
        if existing is None:
            raise CliError("no principal with that identity")
        if not existing["enabled"]:
            print("already disabled")
            return 0
        row = conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.update_principal(%s, %s, %s, false, %s)",
                           (existing["id"], existing["role"], existing["subject_key"], local_actor())).fetchone()
    print_principals([row])
    return 0


def _events(args, settings) -> int:
    with db.connect(settings, "web_write", application="cli-access") as conn:
        principal_id = None
        if args.email is not None:
            existing = _find(conn, args.email)
            if existing is None:
                raise CliError("no principal with that identity")
            principal_id = existing["id"]
        page = access.principal_events(conn, principal_id, None, args.limit)
    print(f"{'EVENT':>6} {'WHEN':<25} {'KIND':<8} {'ROLE':<7} {'SUBJECT':<16} {'ENABLED':<7} {'IDENTITY':<32} ACTOR")
    for row in page["items"]:
        print(f"{row['id']:>6} {row['created_at'].isoformat(timespec='seconds'):<25} {row['event']:<8} "
              f"{row['role']:<7} {row['subject_key'] or '(all)':<16} {'yes' if row['enabled'] else 'no':<7} "
              f"{row['identity']:<32} {row['actor']}")
    return 0


def _events_limit(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        parsed = 0
    if not 1 <= parsed <= access.EVENT_PAGE_MAX:
        raise argparse.ArgumentTypeError(f"limit must be 1-{access.EVENT_PAGE_MAX}: {value!r}")
    return parsed


def _events_arguments(parser):
    parser.add_argument("--email", help="only events of this Google account")
    parser.add_argument("--limit", type=_events_limit, default=access.EVENT_PAGE_DEFAULT,
                        help=f"number of events, newest first (1-{access.EVENT_PAGE_MAX})")


def _list_arguments(parser):
    parser.add_argument("--all", action="store_true", help="include disabled principals")


def _grant_arguments(parser):
    parser.add_argument("email", help="verified Google account email (stored lower-case)")
    parser.add_argument("--role", required=True, choices=("admin", "user", "reader"), help="role to grant")
    parser.add_argument("--subject", metavar="KEY", help="subject the account may see (required for user/reader; "
                                                         "not allowed for admin, which sees all subjects)")


def _revoke_arguments(parser):
    parser.add_argument("email", help="Google account email")


_AUDIT = "Audited in access.principal_events with the actor local:<operating-system user>."

LINK_COLUMNS = "id, chat_user_id, subject_key, acts_as, created_by, created_at, revoked_at"


def print_links(rows) -> None:
    print(f"{'TELEGRAM USER':<14} {'SUBJECT':<16} {'ACTS AS':<34} {'LINKED':<20} STATE")
    for row in rows:
        state = "revoked " + row["revoked_at"].isoformat(timespec="seconds") if row["revoked_at"] else "active"
        print(f"{row['chat_user_id']:<14} {row['subject_key']:<16} {row['acts_as']:<34} "
              f"{row['created_at'].isoformat(timespec='seconds'):<20} {state}")


def _telegram_id(value: str) -> str:
    if not value.isdecimal() or len(value) > 20:
        raise argparse.ArgumentTypeError("a Telegram user id is a number (TELEGRAM_ALLOWED_USERS in the Hermes home)")
    return value


def _acts_as(value: str) -> str:
    if value.startswith("local:") or value.startswith("google:"):
        return value if value.startswith("local:") else "google:" + value[7:].strip().lower()
    if "@" in value:
        return "google:" + value.strip().lower()
    raise argparse.ArgumentTypeError("use an email of a Google principal, or local:<name> for the local admin")


def _link(args, settings) -> int:
    with db.connect(settings, "web_write", application="cli-access") as conn:
        if conn.execute("SELECT 1 FROM health.subjects WHERE subject_key = %s", (args.subject,)).fetchone() is None:
            raise CliError(f"no subject {args.subject}")
        try:
            row = conn.execute(f"SELECT {LINK_COLUMNS} FROM access.link_chat('telegram', %s, %s, %s, %s)",
                               (args.telegram_user_id, args.subject, args.acts_as, local_actor())).fetchone()
        except Exception as exc:  # noqa: BLE001 - the function's message names the rule
            primary = getattr(getattr(exc, "diag", None), "message_primary", None)
            raise CliError(primary or type(exc).__name__) from None
    print_links([row])
    return 0


def _unlink(args, settings) -> int:
    with db.connect(settings, "web_write", application="cli-access") as conn:
        done = conn.execute("SELECT access.unlink_chat('telegram', %s, %s) AS done",
                            (args.telegram_user_id, local_actor())).fetchone()["done"]
    print("unlinked" if done else "no active link for that Telegram user")
    return 0


def _links(args, settings) -> int:
    query = f"SELECT {LINK_COLUMNS} FROM access.chat_links" + ("" if args.all else " WHERE revoked_at IS NULL")
    with db.connect(settings, "web_read", application="cli-access") as conn:
        print_links(conn.execute(query + " ORDER BY created_at").fetchall())
    return 0


def _link_arguments(parser):
    parser.add_argument("telegram_user_id", type=_telegram_id, help="numeric Telegram user id (not the bot's id)")
    parser.add_argument("--subject", required=True, metavar="KEY", help="subject the uploads belong to")
    parser.add_argument("--as", dest="acts_as", required=True, type=_acts_as, metavar="IDENTITY",
                        help="who the chat user acts as in the audit: a Google principal's email (an enabled user "
                             "or admin of the subject) or local:<name> for the local admin")


def _unlink_arguments(parser):
    parser.add_argument("telegram_user_id", type=_telegram_id, help="numeric Telegram user id")


def _links_arguments(parser):
    parser.add_argument("--all", action="store_true", help="include revoked links")

COMMANDS = (
    Command(
        group="access", name="list",
        summary="List Google accounts that may sign in, with role and subject.",
        description="Prints enabled principals from access.principals (add --all for disabled ones). The local "
                    "administrator is not listed: it is not stored and is always admin.",
        login="health_web_read", changes_data=False,
        examples=("health-assist access list", "health-assist access list --all"),
        arguments=_list_arguments, run=_list,
    ),
    Command(
        group="access", name="grant",
        summary="Give a Google account a role (creates or re-enables its principal).",
        description="Creates the principal through access.create_principal(), or, if the account already has "
                    "one, replaces its role and subject and enables it through access.update_principal(). "
                    "user and reader are bound to one subject; admin sees all subjects. " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist access grant someone@example.com --role reader --subject default",
                  "health-assist access grant admin@example.com --role admin"),
        arguments=_grant_arguments, run=_grant,
    ),
    Command(
        group="access", name="revoke",
        summary="Disable a Google account's access (the row is kept for audit).",
        description="Disables the principal through access.update_principal(); the account gets no role from "
                    "then on (within the web app's principal cache time). " + _AUDIT,
        login="health_web_write", changes_data=True,
        examples=("health-assist access revoke someone@example.com",),
        arguments=_revoke_arguments, run=_revoke,
    ),
    Command(
        group="access", name="events",
        summary="Show the audit of principal changes, newest first.",
        description="Prints access.principal_events: who created, changed, enabled or disabled which account, "
                    "with the resulting role, subject and enabled flag.",
        login="health_web_write", changes_data=False,
        examples=("health-assist access events", "health-assist access events --email someone@example.com"),
        arguments=_events_arguments, run=_events,
    ),
    Command(
        group="access", name="link-telegram",
        summary="Link a Telegram user to a subject for intake uploads and review cards.",
        description="Through access.link_chat(): the Telegram user (numeric id, also in TELEGRAM_ALLOWED_USERS "
                    "of the Hermes home) may upload documents for the subject in the private chat with the bot, "
                    "and record Accept/Reject choices that a person confirms in the web app. --as names the web "
                    "identity recorded in the intake audit: a Google principal that is an enabled user or admin "
                    "of the subject, or local:<name>. Linking again replaces the active link; the old one is kept "
                    "as revoked.",
        login="health_web_write", changes_data=True,
        examples=("health-assist access link-telegram 123456789 --subject default --as local:admin",
                  "health-assist access link-telegram 123456789 --subject alex --as someone@example.com"),
        arguments=_link_arguments, run=_link,
    ),
    Command(
        group="access", name="unlink-telegram",
        summary="Revoke a Telegram user's intake link (kept as revoked).",
        description="Through access.unlink_chat(): uploads, review cards and choices from that Telegram user are "
                    "refused from then on.",
        login="health_web_write", changes_data=True,
        examples=("health-assist access unlink-telegram 123456789",),
        arguments=_unlink_arguments, run=_unlink,
    ),
    Command(
        group="access", name="telegram-links",
        summary="List Telegram users linked for intake.",
        description="Prints access.chat_links: Telegram user id, subject, the identity it acts as, when it was "
                    "linked; --all includes revoked links.",
        login="health_web_read", changes_data=False,
        examples=("health-assist access telegram-links", "health-assist access telegram-links --all"),
        arguments=_links_arguments, run=_links,
    ),
)
