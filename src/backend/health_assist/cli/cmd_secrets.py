"""``secrets`` group: deployment secret files (health_assist/deploy_secrets.py)."""

from __future__ import annotations

import getpass
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import deploy_secrets
from .registry import CliError, Command


def _directory(args, settings) -> Path:
    directory = Path(args.dir) if args.dir else settings.secrets_dir
    if directory is None:
        raise CliError("no secrets directory: set HEALTH_SECRETS_DIR or pass --dir")
    return directory


def _print_rows(rows) -> None:
    width = max(len(name) for name, _, _ in rows)
    state_width = max(len(state) for _, state, _ in rows)
    for name, state, purpose in rows:
        print(f"{name:<{width}}  {state:<{state_width}}  {purpose}")


def _read_admin_password(args) -> str | None:
    if args.admin_password_stdin:
        value = sys.stdin.readline()
        if not value:
            raise CliError("--admin-password-stdin: nothing on standard input")
        return value.rstrip("\r\n")
    if args.admin_password_file:
        try:
            return Path(args.admin_password_file).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise CliError(f"--admin-password-file: {exc.strerror}") from None
    return None


def _init(args, settings) -> int:
    directory = _directory(args, settings)
    try:
        report = deploy_secrets.init(
            directory, hosts=deploy_secrets.parse_hosts(args.hosts), admin_user=args.admin_user,
            admin_password=_read_admin_password(args),
            adopt_from=Path(args.adopt_from) if args.adopt_from else None,
            only=frozenset(name.strip() for name in args.only.split(",") if name.strip()) if args.only else None)
    except deploy_secrets.SecretsError as exc:
        raise CliError(str(exc)) from None
    print(f"secrets in {directory}:")
    _print_rows(report.rows)
    if report.missing_required:
        names = ", ".join(report.missing_required)
        raise CliError(f"still missing: {names} (local_admin.htpasswd needs --admin-password-stdin or "
                       "--admin-password-file)")
    return 0


def _init_arguments(parser):
    parser.add_argument("--dir", metavar="DIR", help="secrets directory (default: HEALTH_SECRETS_DIR)")
    parser.add_argument("--hosts", default="localhost,127.0.0.1", metavar="LIST",
                        help="comma-separated host names and IP addresses for a self-signed certificate "
                             "(first one is the common name; default: localhost,127.0.0.1)")
    parser.add_argument("--admin-user", default="admin", metavar="NAME",
                        help="local admin user name for a new htpasswd (default: admin)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--admin-password-stdin", action="store_true",
                        help="read the local admin password from the first line of standard input")
    source.add_argument("--admin-password-file", metavar="FILE", help="read the local admin password from FILE")
    parser.add_argument("--only", metavar="NAMES",
                        help="generate only these comma-separated secrets (adoption is not restricted), e.g. the "
                             "database passwords before PostgreSQL first starts")
    parser.add_argument("--adopt-from", metavar="DIR",
                        help="secrets written by `bundle load --secrets-out`: carried secrets (TLS, htpasswd, "
                             "agent token, Google sign-in) are copied from here where missing")


def _status(args, settings) -> int:
    directory = _directory(args, settings)
    rows = deploy_secrets.status_rows(directory)
    hint = deploy_secrets.htpasswd_hint(directory / deploy_secrets.HTPASSWD)
    if hint:
        rows = [(name, f"{state} ({hint})" if name == deploy_secrets.HTPASSWD else state, purpose)
                for name, state, purpose in rows]
    print(f"secrets in {directory}:")
    _print_rows(rows)
    missing = [name for name, state, _ in rows if state == "missing" and not name.startswith("oauth2_")]
    return 1 if missing else 0


def _status_arguments(parser):
    parser.add_argument("--dir", metavar="DIR", help="secrets directory (default: HEALTH_SECRETS_DIR)")


def _set_admin_password(args, settings) -> int:
    directory = _directory(args, settings)
    if args.password_stdin or args.password_file:
        args.admin_password_stdin, args.admin_password_file = args.password_stdin, args.password_file
        password = _read_admin_password(args)
    else:
        if not sys.stdin.isatty():
            raise CliError("no terminal: use --password-stdin or --password-file "
                           "(interactive use: docker compose run --rm tools secrets set-admin-password)")
        password = getpass.getpass("New local admin password: ")
        if getpass.getpass("Repeat it: ") != password:
            raise CliError("the two entries differ; nothing changed")
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        previous = deploy_secrets.set_admin_password(directory, args.admin_user, password, now)
    except deploy_secrets.SecretsError as exc:
        raise CliError(str(exc)) from None
    print(f"local admin password set for user {args.admin_user!r} in {directory / deploy_secrets.HTPASSWD}")
    if previous:
        print(f"previous file kept as {previous.name}")
    print("apply it with: docker compose restart proxy")
    return 0


def _set_admin_password_arguments(parser):
    parser.add_argument("--dir", metavar="DIR", help="secrets directory (default: HEALTH_SECRETS_DIR)")
    parser.add_argument("--admin-user", default="admin", metavar="NAME", help="user name (default: admin)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--password-stdin", action="store_true",
                        help="read the password from the first line of standard input (no confirmation)")
    source.add_argument("--password-file", metavar="FILE", help="read the password from FILE (no confirmation)")


COMMANDS = (
    Command(
        group="secrets", name="init",
        summary="Create the missing deployment secret files; never overwrites one.",
        description="In HEALTH_SECRETS_DIR (private/secrets): first copies the secrets a loaded bundle carried "
                    "(--adopt-from: TLS pair, local_admin.htpasswd, medical_api_token, oauth2_* files; legacy "
                    "names are accepted and a legacy JSON agent token is unwrapped), then generates what is still "
                    "missing: the six PostgreSQL passwords, both proxy tokens, the agent token, the oauth2-proxy "
                    "cookie secret, the backup password, a self-signed TLS certificate for --hosts (ECDSA P-256, "
                    "825 days) and the local-admin htpasswd (SHA-512 crypt) from a password on stdin or in a "
                    "file. Files are created 0600 with O_EXCL. Prints one line per secret with its state, never a "
                    "value. oauth2_client_secret and oauth2_allowed_emails come from the operator (Google sign-in "
                    "only). Exit status 1 when a required secret is still missing.",
        login="none", changes_data=False,
        examples=("health-assist secrets init --hosts health.example.lan,192.168.1.20 --admin-password-stdin",
                  "health-assist secrets init --only postgres_superuser_password,postgres_migrator_password",
                  "health-assist secrets init --adopt-from /secrets/from-bundle --admin-password-file /run/pw"),
        arguments=_init_arguments, run=_init,
    ),
    Command(
        group="secrets", name="status",
        summary="List the deployment secret files: present or missing, and their mode.",
        description="Shows every secret file the deployment uses with whether it exists and its mode (flags "
                    "files readable by group or others), never a value. Exit status 1 when a secret other than "
                    "the optional Google sign-in files is missing.",
        login="none", changes_data=False,
        examples=("health-assist secrets status",),
        arguments=_status_arguments, run=_status,
    ),
    Command(
        group="secrets", name="set-admin-password",
        summary="Set or change the local admin password (replaces local_admin.htpasswd, keeps the old file).",
        description="Asks for the new password twice on a terminal (or reads it from --password-stdin / "
                    "--password-file for scripts), hashes it with SHA-512 crypt, writes the new "
                    "local_admin.htpasswd (0600) and keeps the previous file as "
                    "local_admin.htpasswd.previous-<UTC time>. At least 12 characters. Never prints the password. "
                    "The proxy reads the file at start: run `docker compose restart proxy` afterwards. Also use it "
                    "to replace a carried legacy file that `secrets status` reports as slow bcrypt.",
        login="none", changes_data=False,
        examples=("health-assist secrets set-admin-password",
                  "printf '%s\\n' \"$PASSWORD\" | health-assist secrets set-admin-password --password-stdin"),
        arguments=_set_admin_password_arguments, run=_set_admin_password,
    ),
)
