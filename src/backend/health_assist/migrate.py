"""Schema migration runner.

Applies ``src/db/schema/NNN_<name>.sql`` in numeric order as ``health_migrator``:

* one transaction per file; the file and its bookkeeping row commit together;
* the bookkeeping table is ``health.schema_migrations (version, sha256, applied_at)``
  where ``version`` is the file stem and ``sha256`` the checksum of the file bytes;
* an applied file whose checksum changed, or an applied version with no file, stops the
  run before anything is applied (create a new numbered file instead of editing one);
* runs hold a session advisory lock so two runners never interleave.

Bootstrap: on an empty database ``health.schema_migrations`` does not exist yet. The
baseline (``001_baseline.sql``) creates it, so the runner records the baseline's row in
the same transaction right after executing the file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.rows import tuple_row

# Same id as the 'migrations' row of ops.lock_ids (that table does not exist before the
# baseline, so the runner cannot look it up).
MIGRATIONS_LOCK_ID = 72419301

_FILE_NAME = re.compile(r"^([0-9]{3})_[a-z0-9_]{1,100}\.sql$")


class MigrationError(Exception):
    """The schema files or the database are not in a state the runner can work with."""


@dataclass(frozen=True)
class MigrationFile:
    version: str  # file stem, e.g. "001_baseline"
    path: Path
    sha256: str


@dataclass(frozen=True)
class MigrationStatus:
    """Applied and pending versions. ``changed`` lists applied files whose checksum
    differs; ``unknown`` lists applied versions without a file."""

    applied: tuple[str, ...]
    pending: tuple[str, ...]
    changed: tuple[str, ...]
    unknown: tuple[str, ...]
    table_exists: bool

    @property
    def latest_file(self) -> str | None:
        versions = sorted(self.applied + self.pending)
        return versions[-1] if versions else None


def discover(schema_dir: Path) -> list[MigrationFile]:
    """List schema files in order. Every ``*.sql`` file must follow ``NNN_name.sql`` and
    numbers must be unique, so a misnamed file is an error rather than silently skipped."""
    if not schema_dir.is_dir():
        raise MigrationError(f"schema directory not found: {schema_dir}")
    files, numbers = [], set()
    for path in sorted(schema_dir.glob("*.sql")):
        match = _FILE_NAME.match(path.name)
        if not match:
            raise MigrationError(f"schema file name must look like 001_name.sql: {path.name}")
        if match.group(1) in numbers:
            raise MigrationError(f"two schema files share the number {match.group(1)}")
        numbers.add(match.group(1))
        files.append(MigrationFile(path.stem, path, hashlib.sha256(path.read_bytes()).hexdigest()))
    if not files:
        raise MigrationError(f"no schema files in {schema_dir}")
    return files


def latest_version(schema_dir: Path) -> str:
    """Version of the newest schema file."""
    return discover(schema_dir)[-1].version


def _query(conn: psycopg.Connection, query: str, params: tuple = ()) -> list[tuple]:
    """Run a query with tuple rows, whatever row factory the connection uses."""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(query, params)
        return cur.fetchall() if cur.description else []


def _applied(conn: psycopg.Connection) -> dict[str, str] | None:
    """version -> sha256 of applied files, or None when the bookkeeping table is absent."""
    if not _query(conn, "SELECT to_regclass('health.schema_migrations') IS NOT NULL")[0][0]:
        return None
    return dict(_query(conn, "SELECT version, sha256 FROM health.schema_migrations"))


def status(conn: psycopg.Connection, schema_dir: Path) -> MigrationStatus:
    """Compare the files with ``health.schema_migrations`` (read-only)."""
    files = discover(schema_dir)
    applied = _applied(conn)
    conn.rollback()
    table_exists = applied is not None
    applied = applied or {}
    by_version = {f.version: f for f in files}
    return MigrationStatus(
        applied=tuple(sorted(applied)),
        pending=tuple(f.version for f in files if f.version not in applied),
        changed=tuple(sorted(v for v, digest in applied.items() if v in by_version and by_version[v].sha256 != digest)),
        unknown=tuple(sorted(v for v in applied if v not in by_version)),
        table_exists=table_exists,
    )


def migrate(conn: psycopg.Connection, schema_dir: Path, progress=lambda message: None) -> list[str]:
    """Apply every pending file; return the versions applied. ``conn`` must be a
    non-autocommit connection as ``health_migrator``."""
    if conn.autocommit:
        raise MigrationError("the migration connection must not be in autocommit mode")
    files = discover(schema_dir)
    conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATIONS_LOCK_ID,))
    conn.commit()
    try:
        state = status(conn, schema_dir)
        if state.changed:
            raise MigrationError("applied schema files were changed (create a new numbered file instead): "
                                 + ", ".join(state.changed))
        if state.unknown:
            raise MigrationError("the database has applied versions with no schema file: " + ", ".join(state.unknown))
        if not state.table_exists and _has_health_schema(conn):
            raise MigrationError("schema 'health' exists but health.schema_migrations does not; "
                                 "refusing to apply the baseline to a database that is not empty")
        applied = []
        for migration in files:
            if migration.version in state.applied:
                continue
            progress(f"applying {migration.version}")
            _apply(conn, migration)
            applied.append(migration.version)
        return applied
    finally:
        conn.rollback()
        conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATIONS_LOCK_ID,))
        conn.commit()


def _has_health_schema(conn: psycopg.Connection) -> bool:
    found = _query(conn, "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'health')")[0][0]
    conn.rollback()
    return found


def _apply(conn: psycopg.Connection, migration: MigrationFile) -> None:
    """Run one file and record it, in one transaction."""
    text = migration.path.read_bytes().decode("utf-8")
    try:
        # No parameters: psycopg sends the whole file, so it may hold many statements.
        conn.execute(text)
        if _query(conn, "SELECT to_regclass('health.schema_migrations') IS NULL")[0][0]:
            raise MigrationError(f"{migration.version} did not create health.schema_migrations")
        conn.execute("INSERT INTO health.schema_migrations (version, sha256) VALUES (%s, %s)",
                     (migration.version, migration.sha256))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
