"""``backup`` group: encrypted backups with retention (health_assist/backup.py)."""

from __future__ import annotations

import datetime
import json
import sys

from .. import backup, db
from .actor import local_actor
from .registry import CliError, Command


def _create(args, settings) -> int:
    keep = args.keep if args.keep is not None else settings.backup_keep
    min_free = args.min_free_mb if args.min_free_mb is not None else settings.backup_min_free_mb
    progress = (lambda line: print(f"  {line}", file=sys.stderr, flush=True)) if args.verbose else (lambda line: None)
    try:
        result = backup.create_backup(settings, local_actor(), keep=keep, min_free_mb=min_free,
                                      include_documents=not args.no_documents, include_secrets=not args.no_secrets,
                                      progress=progress)
    except backup.BackupError as exc:
        raise CliError(f"backup refused or failed: {exc}") from None
    print(f"backup written: {result.path.name} ({result.size_bytes} bytes, sha256 {result.sha256})")
    print(f"contents: {result.tables} tables, {result.files} files, {result.secrets} secrets")
    print(f"retention: keeping {result.kept} backup(s) (--keep {keep})"
          + (f"; deleted {', '.join(result.deleted)}" if result.deleted else ""))
    if not result.recorded:
        raise CliError("the backup was written but could not be recorded in ops.backups")
    return 0


def _create_arguments(parser):
    parser.add_argument("--keep", type=int, metavar="N",
                        help="backups to keep, newest first (default: HEALTH_BACKUP_KEEP)")
    parser.add_argument("--min-free-mb", type=int, metavar="MIB",
                        help="refuse unless this much space is free (default: HEALTH_BACKUP_MIN_FREE_MB)")
    parser.add_argument("--no-documents", action="store_true",
                        help="leave out the evidence files of HEALTH_DOCUMENTS_DIR (database only)")
    parser.add_argument("--no-secrets", action="store_true",
                        help="leave out the carried secrets (TLS, htpasswd, agent token, Google sign-in)")
    parser.add_argument("--verbose", action="store_true", help="print one line per table (to stderr)")


def _list(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-backup-list") as conn:
        rows = backup.history(conn, args.limit)
    present = {path.name for path in backup.backup_files(settings.backup_dir)} if settings.backup_dir else set()
    if args.json:
        for row in rows:
            row["file_present"] = row["file_name"] in present if row["file_name"] else None
        print(json.dumps(rows, default=str, indent=2))
        return 0
    if not rows:
        print("no backups recorded")
        return 0
    print(f"{'FINISHED (UTC)':<20} {'RESULT':<9} {'SIZE':>12} {'FILE':<45} {'ON DISK':<7} SHA-256 / ERROR")
    for row in rows:
        finished = row["finished_at"].astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        on_disk = ("yes" if row["file_name"] in present else "no") if row["file_name"] else ""
        detail = row["sha256"] or row["error_code"] or ""
        print(f"{finished:<20} {row['result']:<9} {row['size_bytes'] or '':>12} {row['file_name'] or '':<45} "
              f"{on_disk:<7} {detail}")
    return 0


def _list_arguments(parser):
    parser.add_argument("--limit", type=int, default=20, metavar="N", help="rows to show (default: 20)")
    parser.add_argument("--json", action="store_true", help="print as JSON")


COMMANDS = (
    Command(
        group="backup", name="create",
        summary="Write an encrypted backup bundle, apply retention and record it.",
        description="Takes the backup lock, checks that HEALTH_BACKUP_DIR has at least three times the size of "
                    "the last backup and at least --min-free-mb free, then runs `bundle export` into "
                    "health-assist-backup-<UTC timestamp>.bundle with the password from "
                    "HEALTH_BACKUP_PASSWORD_FILE: every carried table, the evidence files of "
                    "HEALTH_DOCUMENTS_DIR and the carried secrets of HEALTH_SECRETS_DIR (TLS, local-admin "
                    "htpasswd, agent token, Google sign-in files; database passwords and proxy tokens are not "
                    "carried). Everything is streamed into encrypted members; a failed run leaves no file. Only "
                    "after success the oldest health-assist-backup-*.bundle files beyond --keep are deleted. The "
                    "attempt (time, result, file name, size, SHA-256 of the encrypted file or an error code) is "
                    "recorded in ops.backups and shown in Admin > Operations. Restore with `bundle load` into an "
                    "empty database.",
        login="health_migrator", changes_data=True,
        examples=("health-assist backup create", "health-assist backup create --keep 14 --min-free-mb 4096"),
        arguments=_create_arguments, run=_create,
    ),
    Command(
        group="backup", name="list",
        summary="Show the recorded backups, newest first, and whether each file is still on disk.",
        description="Reads ops.backups: finish time, result, size, file name, whether the file is still in "
                    "HEALTH_BACKUP_DIR (retention deletes old ones) and the SHA-256 of the encrypted file or the "
                    "error code.",
        login="health_web_read", changes_data=False,
        examples=("health-assist backup list", "health-assist backup list --limit 5 --json"),
        arguments=_list_arguments, run=_list,
    ),
)
