"""``db`` group: database state and schema migrations."""

from __future__ import annotations

import json

from .. import db, migrate, validation
from .cmd_documents import resolve_subject
from .registry import Command, no_arguments


def _status(args, settings) -> int:
    schema_dir = settings.resolved_schema_dir()
    latest = migrate.latest_version(schema_dir)
    target = f"{settings.db_host}:{settings.db_port}/{settings.db_name}"
    try:
        conn = db.connect(settings, "migrator", application="cli-db-status")
    except db.DatabaseUnavailable as exc:
        print(f"database: unavailable ({target} as health_migrator: {exc})")
        return 1
    with conn:
        conn.read_only = True
        state = db.classify_connection(conn, latest)
        listing = migrate.status(conn, schema_dir)
    print(f"database: {state.state} ({target} as health_migrator)")
    print(f"schema version: {state.schema_version or 'none'} (latest file: {latest})")
    print(f"applied: {', '.join(listing.applied) or 'none'}")
    print(f"pending: {', '.join(listing.pending) or 'none'}")
    if listing.changed:
        print(f"CHANGED after being applied: {', '.join(listing.changed)}")
    if listing.unknown:
        print(f"applied but no file: {', '.join(listing.unknown)}")
    return 0 if not (listing.changed or listing.unknown) else 1


def _migrate(args, settings) -> int:
    with db.connect(settings, "migrator", application="cli-db-migrate") as conn:
        applied = migrate.migrate(conn, settings.resolved_schema_dir(), progress=print)
    print(f"applied: {', '.join(applied)}" if applied else "nothing to apply: the schema is up to date")
    return 0


def _check(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-db-check") as conn:
        subject = None
        if args.subject is not None:
            subject = resolve_subject(conn, args.subject)
            conn.rollback()
        report = validation.validate_clinical(conn, subject)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"clinical validation of {subject or 'all subjects'}: {report['status'].upper()}")
        for check in report["checks"]:
            line = f"  {check['status']:<7} {check['name']}"
            if check["violations"]:
                line += f": {check['violations']} row(s), e.g. id {', '.join(map(str, check['example_ids']))}"
            print(line)
        print("counts: " + ", ".join(f"{name} {value}" for name, value in report["counts"].items()))
    return 0 if report["status"] == "passed" else 1


def _check_arguments(parser):
    parser.add_argument("--subject", metavar="KEY", help="check one subject (default: every subject)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")


COMMANDS = (
    Command(
        group="db", name="status",
        summary="Show whether the database is reachable and which schema files are applied.",
        description="Connects once, classifies the database (ok, unavailable, schema_empty, schema_outdated) "
                    "and lists applied and pending schema files from HEALTH_SCHEMA_DIR. Reports files whose "
                    "checksum changed after they were applied. Exit status 1 when the database is unavailable "
                    "or a checksum differs.",
        login="health_migrator", changes_data=False,
        examples=("health-assist db status",
                  "HEALTH_DB_HOST=127.0.0.1 health-assist db status"),
        arguments=no_arguments, run=_status,
    ),
    Command(
        group="db", name="migrate",
        summary="Apply pending schema files in order (one transaction per file).",
        description="Applies every pending src/db/schema/NNN_*.sql file as health_migrator, each in its own "
                    "transaction, and records its checksum in health.schema_migrations. On an empty database "
                    "this applies the baseline. Refuses to run if an applied file changed or an applied version "
                    "has no file. Run src/db/roles.sql first (once per database, as the superuser).",
        login="health_migrator", changes_data=True,
        examples=("health-assist db migrate",),
        arguments=no_arguments, run=_migrate,
    ),
    Command(
        group="db", name="check",
        summary="Run the generic clinical validation checks (read-only) and print a report.",
        description="Runs the validate_clinical checks directly, on one read-only snapshot: every observation "
                    "has provenance and the domain of its source; reviewed clinical observations have no "
                    "invented instants or time zones; day-precision values have a date and no instant; reviewed "
                    "record types are known; health.exact_observations matches its rule; hashes are 64 hex "
                    "digits; deletion receipts are consistent. Reports counts and failing row ids, never row "
                    "contents. Exit status 1 when a check fails. The same checks run as the validate_clinical job.",
        login="health_web_read", changes_data=False,
        examples=("health-assist db check", "health-assist db check --subject default --json"),
        arguments=_check_arguments, run=_check,
    ),
)
