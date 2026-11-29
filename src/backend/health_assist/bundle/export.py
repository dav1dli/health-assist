"""Export a database (legacy or baseline) plus evidence files and secrets into a bundle.

All tables are read in ONE 'REPEATABLE READ READ ONLY' transaction, so the bundle is a
consistent snapshot. COPY output streams straight into encrypted zip members.
"""

import os
import stat

import psycopg
from psycopg import sql

from . import legacy_mapping, tables
from .archive import (BUNDLE_COMPATIBLE_MIGRATIONS, SCHEMA, BundleError, BundleWriter, check_relative_path,
                      check_secret_name)
from .db import quote_table

COPY_OPTIONS = "(FORMAT csv, HEADER true, ENCODING 'UTF8')"


# ---- Evidence files and secrets -------------------------------------------------------

def collect_files(root):
    """Every file under root as (relative posix path, absolute path), sorted.

    Nothing is skipped silently: hidden files are included; a symlink is followed only
    if it points to a regular file inside root; anything else (escaping or directory
    symlinks, devices, sockets, FIFOs) stops the export.
    """
    root = os.path.realpath(root)
    if not os.path.isdir(root):
        raise BundleError(f"documents directory {root} does not exist")
    found = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted(dirnames):
            path = os.path.join(directory, name)
            if os.path.islink(path):
                raise BundleError(f"directory symlink {os.path.relpath(path, root)} is not supported")
        for name in filenames:
            path = os.path.join(directory, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            if os.path.islink(path):
                target = os.path.realpath(path)
                if os.path.commonpath([root, target]) != root:
                    raise BundleError(f"symlink {relative} points outside the documents directory")
                path = target
            if not stat.S_ISREG(os.stat(path).st_mode):
                raise BundleError(f"{relative} is not a regular file")
            found.append((check_relative_path(relative), path))
    return sorted(found)


def collect_secrets(directory, names):
    """The named secret files (plain names, regular files inside directory)."""
    if names and not directory:
        raise BundleError("--secret requires --secrets DIR")
    result = []
    for name in names:
        check_secret_name(name)
        path = os.path.join(directory, name)
        if os.path.islink(path) or not os.path.isfile(path):
            raise BundleError(f"secret {name} is missing or not a regular file in {directory}")
        result.append((name, path))
    if len({n for n, _ in result}) != len(result):
        raise BundleError("a secret is named twice")
    return result


# ---- Table export ---------------------------------------------------------------------

def _copy_query(cur, writer, name, query):
    """Stream one SELECT as CSV into the bundle; the row count comes from the same snapshot."""
    cur.execute(sql.SQL("SELECT * FROM ({}) q LIMIT 0").format(query))
    columns = [d.name for d in cur.description]
    cur.execute(sql.SQL("SELECT count(*) FROM ({}) q").format(query))
    rows = cur.fetchone()[0]

    def write_csv(write):
        with cur.copy(sql.SQL("COPY ({}) TO STDOUT " + COPY_OPTIONS).format(query)) as copy:
            for chunk in copy:
                write(chunk)

    writer.add_table(name, columns, rows, write_csv)
    return rows


def _begin_snapshot(conn):
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True


def _write_bundle(conn, args, password, source, table_queries, subjects, progress):
    files = collect_files(args.documents) if args.documents else []
    secrets = collect_secrets(args.secrets, args.secret or [])
    with BundleWriter(args.output, password, source) as writer:
        writer.manifest["subjects"] = subjects
        with conn.cursor() as cur:
            for name, query in table_queries:
                rows = _copy_query(cur, writer, name, query)
                progress(f"table {name}: {rows} rows")
        for relative, path in files:
            writer.add_file(relative, path)
        progress(f"files: {len(files)}")
        for name, path in secrets:
            writer.add_secret(name, path)
        progress(f"secrets: {len(secrets)}")
        conn.rollback()  # end the read-only snapshot
        manifest = writer.manifest
    return manifest


def export_legacy(conn, args, password, progress=print):
    """Export the legacy database (migrations 001-034) mapped to the baseline."""
    _begin_snapshot(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT max(version) FROM health.schema_migrations")
        latest = cur.fetchone()[0]
        if latest is None or not latest.startswith("034_"):
            raise BundleError(f"legacy database is at migration {latest!r}, expected 034_*")
        problems = []
        for table, rule, predicate in legacy_mapping.PREFLIGHT:
            cur.execute(legacy_mapping.preflight_sql(table, predicate))
            count = cur.fetchone()[0]
            if count:
                problems.append(f"  {table}: {count} row(s) violate '{rule}'")
        if problems:
            raise BundleError("legacy data does not fit the baseline (nothing was written):\n" + "\n".join(problems))
    queries = [(name, sql.SQL(legacy_mapping.mapping_sql(name))) for name in tables.CARRIED_TABLES
               if name not in tables.ADDED_TABLES]
    return _write_bundle(conn, args, password, "legacy-034", queries,
                         [legacy_mapping.BUNDLE_SUBJECT], progress)


def export_current(conn, args, password, progress=print):
    """Back up a baseline database: plain COPY of every carried table plus subjects and access."""
    _begin_snapshot(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT version FROM health.schema_migrations ORDER BY version")
        applied = [row[0] for row in cur.fetchall()]
        if applied and (applied[0] != SCHEMA or not set(applied) <= set(BUNDLE_COMPATIBLE_MIGRATIONS)):
            raise BundleError(f"database has migrations {applied}; this tool writes schema {SCHEMA} only")
        cur.execute("SELECT subject_key FROM health.subjects ORDER BY subject_key")
        subjects = [row[0] for row in cur.fetchall()]
        names = []
        for name in tables.NEW_SCHEMA_EXPORT:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (name,))
            if cur.fetchone()[0]:
                names.append(name)
            elif name in tables.REMOVED_TABLES:
                progress(f"table {name}: removed by {tables.REMOVED_TABLES[name]}; not exported")
            elif name in tables.ADDED_TABLES:
                progress(f"table {name}: added by {tables.ADDED_TABLES[name]}, not applied here; not exported")
            else:
                raise BundleError(f"database has no table {name}; is the schema applied?")
    queries = [(name, sql.SQL("SELECT * FROM {}").format(quote_table(name))) for name in names]
    return _write_bundle(conn, args, password, "health-assist", queries, subjects, progress)
