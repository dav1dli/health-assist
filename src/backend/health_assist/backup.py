"""Encrypted backups: ``bundle export`` with a free-space check, retention and a history.

``create_backup`` runs as ``health_migrator`` (like ``bundle export``):

1. reads the backup password (a 0600 file) and takes the ``backup`` advisory lock, so two
   backups never run at once;
2. free-space preflight on the backup directory: refuses unless the free space is at least
   three times the size of the last backup (the last recorded success, else the largest
   backup file present) and at least ``min_free_mb``;
3. writes ``health-assist-backup-<UTC timestamp>.bundle`` through the bundle exporter,
   which streams everything into AES-256 encrypted members (no plaintext ever touches the
   disk; a partial file is removed on failure);
4. only after that succeeded: deletes the oldest ``health-assist-backup-*.bundle`` files
   beyond ``keep`` (never anything else, never the new file);
5. records the attempt in ``ops.backups`` (time, result, file name, size and SHA-256 of the
   encrypted file, or an error code); Admin › Operations shows the latest.

Restore is ``bundle load`` into an empty database (docs/deployment-local.md).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import psycopg

from . import db, deploy_secrets
from .bundle import archive
from .bundle import db as bundle_db
from .bundle import export
from .config import Settings

FILE_PATTERN = re.compile(r"^health-assist-backup-(\d{8}T\d{6}Z)\.bundle$")
MIB = 1 << 20
SPACE_FACTOR = 3


class BackupError(Exception):
    """The backup was refused or failed; the message never contains data or secrets."""


@dataclass
class BackupResult:
    path: Path
    size_bytes: int
    sha256: str
    tables: int
    files: int
    secrets: int
    deleted: list[str] = field(default_factory=list)
    kept: int = 0
    recorded: bool = True


def backup_files(directory: Path) -> list[Path]:
    """Backup bundles in ``directory``, oldest first (by the timestamp in the name)."""
    if not directory.is_dir():
        return []
    found = [path for path in directory.iterdir() if FILE_PATTERN.match(path.name) and path.is_file()
             and not path.is_symlink()]
    return sorted(found, key=lambda path: path.name)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(archive.CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record(control: psycopg.Connection, started: datetime.datetime, actor: str, *, result: str,
            file_name: str | None = None, size: int | None = None, sha256: str | None = None,
            error_code: str | None = None, kept: int | None = None, deleted: int | None = None) -> None:
    control.execute(
        "INSERT INTO ops.backups (started_at, result, file_name, size_bytes, sha256, error_code, kept, deleted, "
        "recorded_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (started, result, file_name, size, sha256, error_code, kept, deleted, actor))


def last_backup_size(control: psycopg.Connection, directory: Path) -> int:
    row = control.execute("SELECT size_bytes FROM ops.backups WHERE result = 'succeeded' "
                          "ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
    if row is not None:
        return int(row["size_bytes"])
    return max((path.stat().st_size for path in backup_files(directory)), default=0)


def required_free_bytes(last_size: int, min_free_mb: int) -> int:
    return max(SPACE_FACTOR * last_size, min_free_mb * MIB)


def _export_args(settings: Settings, output: Path, include_documents: bool, include_secrets: bool):
    documents = settings.documents_dir if include_documents else None
    if documents is not None and not documents.is_dir():
        documents = None
    names: list[str] = []
    if include_secrets and settings.secrets_dir is not None and settings.secrets_dir.is_dir():
        names = [name for name in deploy_secrets.CARRIED if (settings.secrets_dir / name).is_file()]
    return argparse.Namespace(
        dsn_env=None, pg_host=settings.db_host, pg_port=settings.db_port, pg_dbname=settings.db_name,
        pg_user="health_migrator",
        pg_password_file=str(settings.migrator_password_file) if settings.migrator_password_file else None,
        output=str(output), documents=str(documents) if documents else None,
        secrets=str(settings.secrets_dir) if names else None, secret=names)


def create_backup(settings: Settings, actor: str, *, keep: int, min_free_mb: int, include_documents: bool = True,
                  include_secrets: bool = True, progress=lambda line: None) -> BackupResult:
    if keep < 1:
        raise BackupError("--keep must be at least 1")
    directory = settings.backup_dir
    if directory is None or not directory.is_dir():
        raise BackupError(f"backup directory {directory} does not exist (HEALTH_BACKUP_DIR)")
    try:
        password = archive.read_password(str(settings.backup_password_file))
    except archive.BundleError as exc:
        raise BackupError(f"backup password (HEALTH_BACKUP_PASSWORD_FILE): {exc}") from None

    started = datetime.datetime.now(datetime.timezone.utc)
    with db.connect(settings, "migrator", application="cli-backup", autocommit=True) as control:
        lock = control.execute("SELECT pg_try_advisory_lock(ops.lock_id('backup')) AS taken").fetchone()
        if not lock["taken"]:
            raise BackupError("another backup is running")

        last_size = last_backup_size(control, directory)
        needed = required_free_bytes(last_size, min_free_mb)
        free = shutil.disk_usage(directory).free
        if free < needed:
            _record(control, started, actor, result="failed", error_code="insufficient_space")
            raise BackupError(f"not enough free space in {directory}: {free // MIB} MiB free, {needed // MIB} MiB "
                              f"needed (3 x last backup {last_size // MIB} MiB, minimum {min_free_mb} MiB)")

        stamp = started
        while (directory / f"health-assist-backup-{stamp.strftime('%Y%m%dT%H%M%SZ')}.bundle").exists():
            stamp += datetime.timedelta(seconds=1)  # one backup per second name; never overwrite
        name = f"health-assist-backup-{stamp.strftime('%Y%m%dT%H%M%SZ')}.bundle"
        output = directory / name
        args = _export_args(settings, output, include_documents, include_secrets)
        try:
            conn = bundle_db.connect(args)
            try:
                manifest = export.export_current(conn, args, password, progress)
            finally:
                conn.close()
        except BaseException as exc:
            code = "interrupted" if isinstance(exc, (KeyboardInterrupt, archive.Terminated)) else "export_failed"
            try:
                _record(control, started, actor, result="failed", error_code=code)
            except psycopg.Error:
                pass
            if isinstance(exc, archive.BundleError):
                raise BackupError(f"export failed: {exc}") from None
            raise

        size, sha256 = output.stat().st_size, _sha256(output)
        result = BackupResult(path=output, size_bytes=size, sha256=sha256, tables=len(manifest["tables"]),
                              files=len(manifest["files"]), secrets=len(manifest["secrets"]))
        existing = backup_files(directory)
        for old in existing[:max(0, len(existing) - keep)]:
            if old.name == name:
                continue
            old.unlink()
            result.deleted.append(old.name)
        result.kept = len(backup_files(directory))
        try:
            _record(control, started, actor, result="succeeded", file_name=name, size=size, sha256=sha256,
                    kept=result.kept, deleted=len(result.deleted))
        except psycopg.Error:
            result.recorded = False
        return result


def history(conn: psycopg.Connection, limit: int = 20) -> list[dict]:
    return conn.execute("SELECT id, started_at, finished_at, result, file_name, size_bytes, sha256, error_code, kept, "
                        "deleted, recorded_by FROM ops.backups ORDER BY finished_at DESC, id DESC LIMIT %s",
                        (limit,)).fetchall()
