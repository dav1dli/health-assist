"""``bundle`` group: the encrypted data bundle commands (docs/reference/bundle.md).

Thin wrappers around ``health_assist.bundle.commands``; ``python -m health_assist.bundle``
keeps working with the same options. Difference: for ``export`` and ``load`` the
connection options not given on the command line default to the HEALTH_DB_* settings
as health_migrator. ``export-legacy`` always needs explicit connection options because
it reads the legacy database.
"""

from __future__ import annotations

import functools

from ..bundle import commands as bundle_commands
from .registry import Command


def _fill_connection_defaults(args, settings) -> None:
    """Use the configured database as health_migrator for options left unset."""
    if args.dsn_env:
        return
    defaults = {"pg_host": settings.db_host, "pg_port": settings.db_port, "pg_dbname": settings.db_name,
                "pg_user": "health_migrator", "pg_password_file": settings.migrator_password_file}
    for option, value in defaults.items():
        if getattr(args, option) is None:
            setattr(args, option, str(value) if option == "pg_password_file" and value else value)


def _run(command: str, args, settings) -> int:
    args.command = command
    if command in ("export", "load"):
        _fill_connection_defaults(args, settings)
    return bundle_commands.execute(args)


def _command(name, summary, description, login, changes, examples):
    return Command(group="bundle", name=name, summary=summary, description=description, login=login,
                   changes_data=changes, examples=examples,
                   arguments=functools.partial(bundle_commands.add_arguments, name),
                   run=functools.partial(_run, name))


_PASSWORD = "The bundle password is read from --password-file (mode 0600)."

COMMANDS = (
    _command("export",
             "Write an encrypted backup bundle of a baseline database.",
             "Reads every carried table in one read-only snapshot and streams it, plus the evidence files "
             "under --documents and the named --secret files, into a new AES-256 encrypted bundle. The "
             "output is never overwritten. Connection options default to the configured database. " + _PASSWORD,
             "health_migrator", False,
             ("health-assist bundle export --documents private/documents --output private/backup.bundle "
              "--password-file private/bundle.pw",)),
    _command("verify",
             "Check a bundle's members against its manifest (no database).",
             "Decrypts and checks the manifest, the member set, every member's size and SHA-256, and member "
             "paths. Prints counts only, never contents. " + _PASSWORD,
             "none", False,
             ("health-assist bundle verify --bundle private/backup.bundle --password-file private/bundle.pw",)),
    _command("load",
             "Load a verified bundle into an empty baseline database.",
             "Verifies the bundle, then loads all tables in one transaction (refused unless the target tables "
             "are empty) and writes evidence files and secrets (0600, never overwriting). Derived wellbeing "
             "tables stay empty until a refresh. Connection options default to the configured database. "
             + _PASSWORD,
             "health_migrator", True,
             ("health-assist bundle load --bundle private/backup.bundle --password-file private/bundle.pw "
              "--files-out private/documents --secrets-out private/secrets",)),
    _command("export-legacy",
             "Export the legacy database (migrations 001-034) as a baseline bundle.",
             "Connects to the legacy database, checks it is at migration 034, runs the preflight checks and "
             "maps every carried table to the baseline (docs/migration/legacy-mapping.md). Connection options are "
             "required (they name the legacy database). " + _PASSWORD,
             "health_migrator (legacy database)", False,
             ("health-assist bundle export-legacy --pg-host 127.0.0.1 --pg-port 5432 --pg-dbname health_assistant "
              "--pg-user health_migrator --pg-password-file private/legacy-migrator.pw --documents private/documents "
              "--output private/legacy.bundle --password-file private/bundle.pw",)),
)
