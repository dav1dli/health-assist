"""``db`` group: database state and schema migrations."""

from __future__ import annotations

from .. import db, migrate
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
)
