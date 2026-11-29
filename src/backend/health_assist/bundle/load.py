"""Load a verified bundle into an empty baseline database, plus its files and secrets.

Everything happens in ONE transaction: each table member streams into a transient
staging table (COPY ... FROM STDIN), then 'INSERT ... OVERRIDING SYSTEM VALUE SELECT'
moves the rows into the target so that identity columns keep their ids and the
baseline's triggers and constraints check every row. Identity sequences are then reset
to max(id), row counts are compared with the manifest, files and secrets are written,
and only then is the transaction committed. On any failure the transaction is rolled
back and files written by this run are removed.
"""

import contextlib
import hashlib
import os

from psycopg import sql

from . import tables
from .archive import BundleError, check_relative_path, check_secret_name
from .db import quote_table


def _target_columns(cur, name):
    cur.execute("""SELECT a.attname FROM pg_catalog.pg_attribute a
                    WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
                    ORDER BY a.attnum""", (name,))
    return [row[0] for row in cur.fetchall()]


def _table_exists(cur, name):
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (name,))
    return cur.fetchone()[0]


def _removed_in_target(cur, by_name):
    """Bundle tables the target schema does not have: removed by a later migration, or
    added by a migration the target has not applied yet.

    Their members must be empty: a non-empty member would lose rows, so the load is
    refused. Any other table missing from the target is an error.
    """
    removed = []
    for name, entry in by_name.items():
        if _table_exists(cur, name):
            continue
        if name in tables.ADDED_TABLES:
            if entry["rows"]:
                raise BundleError(
                    f"{name}: the bundle carries {entry['rows']} row(s), but the target schema predates this table "
                    f"({tables.ADDED_TABLES[name]}); run `db migrate` on the target first.")
            removed.append(name)
            continue
        if name not in tables.REMOVED_TABLES:
            raise BundleError(f"target database has no table {name}; is the schema applied?")
        if entry["rows"]:
            raise BundleError(
                f"{name}: the bundle carries {entry['rows']} row(s), but the target schema removed this table "
                f"({tables.REMOVED_TABLES[name]}); refusing to load. Load into a database before that migration, "
                "move the rows, then migrate.")
        removed.append(name)
    return removed


def _check_empty(cur):
    busy = []
    for name in tables.MUST_BE_EMPTY:
        if (name in tables.REMOVED_TABLES or name in tables.ADDED_TABLES) and not _table_exists(cur, name):
            continue
        cur.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(quote_table(name)))
        if cur.fetchone()[0]:
            busy.append(name)
    if busy:
        raise BundleError("target database is not empty; refusing to load. Non-empty tables: " + ", ".join(busy))


def _subject_mapping(cur, manifest, names, target_subject):
    """Bundle subject -> target subject.

    A bundle that carries health.subjects (a backup) keeps its subject keys. A bundle
    without it (a legacy export) has one subject, which is mapped to --target-subject or,
    by default, to the target's default subject.
    """
    if tables.SUBJECTS_TABLE in names:
        if target_subject:
            raise BundleError("--target-subject cannot be used with a bundle that carries health.subjects")
        return None
    subjects = manifest["subjects"]
    if len(subjects) > 1:
        raise BundleError("a bundle without health.subjects must have at most one subject")
    if target_subject is None:
        cur.execute("SELECT subject_key FROM health.subjects WHERE is_default")
        row = cur.fetchone()
        if row is None:
            raise BundleError("target database has no default subject")
        target_subject = row[0]
    else:
        cur.execute("SELECT 1 FROM health.subjects WHERE subject_key = %s", (target_subject,))
        if cur.fetchone() is None:
            raise BundleError(f"target subject {target_subject!r} does not exist")
    return (subjects[0] if subjects else None, target_subject)


# Staging tables live in a schema created and dropped inside the load transaction (the
# migrator has CREATE on the database but no TEMPORARY privilege), so a failed load
# leaves nothing behind.
STAGE_SCHEMA = "bundle_load_stage"


def _stage(cur, reader, entry, index):
    """COPY one member into a staging table with the target's column types."""
    stage = sql.Identifier(STAGE_SCHEMA, f"t{index}")
    columns = sql.SQL(", ").join(map(sql.Identifier, entry["columns"]))
    cur.execute(sql.SQL("CREATE TABLE {} AS SELECT {} FROM {} WITH NO DATA")
                .format(stage, columns, quote_table(entry["name"])))
    with cur.copy(sql.SQL("COPY {} ({}) FROM STDIN (FORMAT csv, HEADER MATCH, ENCODING 'UTF8')")
                  .format(stage, columns)) as copy:
        for chunk in reader.stream_member(entry["member"], entry["sha256"], entry["bytes"]):
            copy.write(chunk)
    cur.execute(sql.SQL("SELECT count(*) FROM {}").format(stage))
    if cur.fetchone()[0] != entry["rows"]:
        raise BundleError(f"{entry['name']}: member row count differs from the manifest")
    return stage


def _insert(cur, entry, stage, mapping):
    """Move staged rows into the target, mapping the subject column if needed."""
    name, columns = entry["name"], entry["columns"]
    select = []
    for column in columns:
        if mapping and column == "subject_key":
            source, target = mapping
            cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE subject_key IS DISTINCT FROM %s "
                                "AND subject_key IS NOT NULL").format(stage), (source,))
            if cur.fetchone()[0]:
                raise BundleError(f"{name}: rows belong to a subject not listed in the manifest")
            select.append(sql.SQL("CASE WHEN subject_key IS NULL THEN NULL ELSE {} END")
                          .format(sql.Literal(target)))
        else:
            select.append(sql.Identifier(column))
    cur.execute(sql.SQL("INSERT INTO {} ({}) OVERRIDING SYSTEM VALUE SELECT {} FROM {}").format(
        quote_table(name), sql.SQL(", ").join(map(sql.Identifier, columns)), sql.SQL(", ").join(select), stage))
    cur.execute(sql.SQL("DROP TABLE {}").format(stage))


def _upsert_subjects(cur, entry, stage):
    """Subjects: the baseline seeds one; bundle subjects replace or add rows."""
    columns = entry["columns"]
    cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE is_default").format(stage))
    if cur.fetchone()[0] != 1:
        raise BundleError("health.subjects in the bundle must have exactly one default subject")
    # The partial unique index allows one default at a time; the deferred trigger checks
    # "exactly one" at commit.
    cur.execute("UPDATE health.subjects SET is_default = false WHERE is_default")
    updates = sql.SQL(", ").join(sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(c))
                                 for c in columns if c != "subject_key")
    names = sql.SQL(", ").join(map(sql.Identifier, columns))
    cur.execute(sql.SQL("INSERT INTO health.subjects ({0}) SELECT {0} FROM {1} ORDER BY is_default "
                        "ON CONFLICT (subject_key) DO UPDATE SET {2}").format(names, stage, updates))
    cur.execute(sql.SQL("DROP TABLE {}").format(stage))


def _reset_sequences(cur, names):
    """Set every identity/serial sequence of the loaded tables to max(column)."""
    for name in names:
        cur.execute("""SELECT a.attname, pg_catalog.pg_get_serial_sequence(%s, a.attname)
                         FROM pg_catalog.pg_attribute a
                        WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped""", (name, name))
        for column, sequence in cur.fetchall():
            if sequence is None:
                continue
            cur.execute(sql.SQL("SELECT max({}) FROM {}").format(sql.Identifier(column), quote_table(name)))
            top = cur.fetchone()[0]
            if top is None:
                cur.execute("SELECT setval(%s, 1, false)", (sequence,))
            else:
                cur.execute("SELECT setval(%s, %s, true)", (sequence, top))


# ---- Files and secrets ----------------------------------------------------------------

class _Written:
    """Tracks files and directories created by this run so a failure can remove them."""

    def __init__(self):
        self.files, self.dirs = [], []

    def makedirs(self, path):
        missing = []
        while not os.path.isdir(path):
            missing.append(path)
            path = os.path.dirname(path)
        for directory in reversed(missing):
            os.mkdir(directory, 0o700)
            self.dirs.append(directory)

    def undo(self):
        for path in reversed(self.files):
            with contextlib.suppress(OSError):
                os.unlink(path)
        for path in reversed(self.dirs):
            with contextlib.suppress(OSError):
                os.rmdir(path)


def _output_path(root, relative):
    root = os.path.realpath(root)
    path = os.path.join(root, *relative.split("/"))
    parent = os.path.dirname(path)
    while not os.path.exists(parent):  # check the nearest existing ancestor for escapes
        parent = os.path.dirname(parent)
    existing = os.path.realpath(parent)
    # Safe when the nearest existing directory is inside root, or is an ancestor of root
    # (root does not exist yet, so nothing below it can redirect the write).
    if os.path.commonpath([root, existing]) not in (root, existing):
        raise BundleError(f"{relative} would be written outside {root}")
    return path


def _same_file(path, entry):
    """True when path is a regular file whose size and sha256 equal the manifest entry."""
    if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) != entry["bytes"]:
        return False
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == entry["sha256"]


def _plan_outputs(manifest, files_out, secrets_out):
    """Check every output path BEFORE any database work.

    A file that already exists with identical content is kept and skipped (re-running a
    load or bootstrap is harmless). Any other existing file stops the load immediately,
    so a long database load never fails at the very end. Returns the paths to skip.
    """
    if manifest["files"] and not files_out:
        raise BundleError("the bundle has files; --files-out is required")
    if manifest["secrets"] and not secrets_out:
        raise BundleError("the bundle has secrets; --secrets-out is required")
    skip = set()
    for root, entries, name_of in ((files_out, manifest["files"], lambda e: check_relative_path(e["path"])),
                                   (secrets_out, manifest["secrets"], lambda e: check_secret_name(e["name"]))):
        for entry in entries:
            path = _output_path(root, name_of(entry))
            if os.path.lexists(path):
                if not _same_file(path, entry):
                    raise BundleError(f"{path} already exists with different content; refusing to overwrite")
                skip.add(path)
    return skip


def _write_member(reader, written, root, relative, entry, skip=frozenset()):
    path = _output_path(root, relative)
    if path in skip:
        return
    written.makedirs(os.path.dirname(path))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        raise BundleError(f"{path} already exists; refusing to overwrite") from None
    written.files.append(path)
    with os.fdopen(fd, "wb") as handle:
        for chunk in reader.stream_member(entry["member"], entry["sha256"], entry["bytes"]):
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())


def _write_outputs(reader, manifest, files_out, secrets_out, written, skip):
    if manifest["files"]:
        written.makedirs(os.path.abspath(files_out))
    for entry in manifest["files"]:
        _write_member(reader, written, files_out, check_relative_path(entry["path"]), entry, skip)
    if manifest["secrets"]:
        written.makedirs(os.path.abspath(secrets_out))
    for entry in manifest["secrets"]:
        _write_member(reader, written, secrets_out, check_secret_name(entry["name"]), entry, skip)


# ---- Load -----------------------------------------------------------------------------

def load(conn, reader, args, progress=print):
    """Load the (already verified) bundle opened by reader. Returns per-table row counts."""
    manifest = reader.manifest
    by_name = {entry["name"]: entry for entry in manifest["tables"]}
    unknown = set(by_name) - set(tables.LOAD_ORDER)
    if unknown:
        raise BundleError(f"bundle carries tables this tool does not load: {sorted(unknown)}")
    skip = _plan_outputs(manifest, args.files_out, args.secrets_out)
    if skip:
        progress(f"{len(skip)} output file(s) already present with identical content; kept")
    written = _Written()
    loaded = {}
    try:
        with conn.cursor() as cur:
            removed = _removed_in_target(cur, by_name)
            for name in removed:
                why = (f"removed by {tables.REMOVED_TABLES[name]}" if name in tables.REMOVED_TABLES
                       else f"added by {tables.ADDED_TABLES[name]}, not applied in the target")
                progress(f"table {name}: empty, {why}; skipped")
            order = [name for name in tables.LOAD_ORDER if name in by_name and name not in removed]
            _check_empty(cur)
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(STAGE_SCHEMA)))
            for name in order:
                if _target_columns(cur, name) != by_name[name]["columns"]:
                    raise BundleError(f"{name}: bundle columns do not match the target schema")
            mapping = _subject_mapping(cur, manifest, by_name, args.target_subject)
            if mapping:
                progress(f"subject {mapping[0]!r} -> {mapping[1]!r}")
            for index, name in enumerate(order):
                entry = by_name[name]
                stage = _stage(cur, reader, entry, index)
                if name == tables.SUBJECTS_TABLE:
                    _upsert_subjects(cur, entry, stage)
                else:
                    _insert(cur, entry, stage, mapping)
                progress(f"table {name}: {entry['rows']} rows")
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(STAGE_SCHEMA)))
            _reset_sequences(cur, order)
            for name in order:
                cur.execute(sql.SQL("SELECT count(*) FROM {}").format(quote_table(name)))
                count = cur.fetchone()[0]
                expected = by_name[name]["rows"]
                if name == tables.SUBJECTS_TABLE:
                    ok = count >= expected
                else:
                    ok = count == expected
                if not ok:
                    raise BundleError(f"{name}: {count} rows after load, manifest says {expected}")
                loaded[name] = count
        _write_outputs(reader, manifest, args.files_out, args.secrets_out, written, skip)
        conn.commit()
    except BaseException:
        with contextlib.suppress(Exception):
            conn.rollback()
        written.undo()
        raise
    return loaded
