"""Command line: python -m health_assist.bundle <command> (PYTHONPATH=src/backend).

Commands
  export-legacy  legacy database (migrations 001-034) -> bundle, mapped to the baseline
  export         baseline database -> bundle (backup)
  verify         check every member against the manifest; print counts only
  load           verified bundle -> empty baseline database, files and secrets

Exit status: 0 success, 1 bundle/data error, 2 usage error, 130 interrupted.
"""

import argparse
import sys

import psycopg

from . import archive
from .archive import BundleError
from .db import add_connection_arguments


def _parser():
    parser = argparse.ArgumentParser(prog="python -m health_assist.bundle",
                                     description="Encrypted Health Assist data bundles (docs/spec/bundle.md)")
    commands = parser.add_subparsers(dest="command", required=True)

    def password(p):
        p.add_argument("--password-file", required=True, metavar="FILE",
                       help="bundle password (mode 0600; trailing newline ignored)")

    def bundle_inputs(p):
        p.add_argument("--documents", metavar="DIR", help="evidence files to include (whole tree)")
        p.add_argument("--secrets", metavar="DIR", help="directory holding the secret files named by --secret")
        p.add_argument("--secret", metavar="NAME", nargs="+", default=[], help="secret file names to include")
        p.add_argument("--output", required=True, metavar="FILE", help="bundle to create (never overwritten)")

    for name, text in (("export-legacy", "export the legacy database (connect as health_migrator)"),
                       ("export", "export a baseline database (backup)")):
        p = commands.add_parser(name, help=text)
        add_connection_arguments(p)
        bundle_inputs(p)
        password(p)

    p = commands.add_parser("verify", help="verify a bundle (hashes, sizes, member names)")
    p.add_argument("--bundle", required=True, metavar="FILE")
    password(p)

    p = commands.add_parser("load", help="load a bundle into an empty baseline database (as health_migrator)")
    p.add_argument("--bundle", required=True, metavar="FILE")
    password(p)
    add_connection_arguments(p)
    p.add_argument("--files-out", metavar="DIR", help="where to write evidence files (created 0700)")
    p.add_argument("--secrets-out", metavar="DIR", help="where to write secrets (created 0700)")
    p.add_argument("--target-subject", metavar="KEY",
                   help="subject for a bundle without health.subjects (default: the target's default subject)")
    return parser


def _progress(message):
    print(message, file=sys.stderr, flush=True)


def _verify(args, password):
    with archive.BundleReader(args.bundle, password) as reader:
        manifest = reader.verify()
    print("bundle OK")
    for line in archive.summary_lines(manifest):
        print(line)


def _export(args, password, legacy):
    from . import db, export
    conn = db.connect(args)
    try:
        run = export.export_legacy if legacy else export.export_current
        manifest = run(conn, args, password, _progress)
    finally:
        conn.close()
    print(f"wrote {args.output}")
    for line in archive.summary_lines(manifest):
        print(line)


def _load(args, password):
    from . import db, load
    with archive.BundleReader(args.bundle, password) as reader:
        manifest = reader.verify()
        _progress("bundle verified")
        conn = db.connect(args)
        try:
            load.load(conn, reader, args, _progress)
        finally:
            conn.close()
    print("load OK (derived wellbeing tables are empty: queue refresh_wellbeing jobs to rebuild them)")
    for line in archive.summary_lines(manifest):
        print(line)


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        password = archive.read_password(args.password_file)
        if args.command == "verify":
            _verify(args, password)
        elif args.command in ("export-legacy", "export"):
            _export(args, password, legacy=args.command == "export-legacy")
        elif args.command == "load":
            _load(args, password)
        return 0
    except BundleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except archive.Terminated as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 143
    except psycopg.Error as exc:
        print(f"error: database: {_describe_db_error(exc)}", file=sys.stderr)
        return 1


def _describe_db_error(exc):
    """Name the failing table/column/constraint without echoing row values: details and
    context are never printed, and data-exception messages (class 22, which quote the bad
    input) are cut before the value."""
    diag = exc.diag
    message = diag.message_primary or type(exc).__name__
    if (diag.sqlstate or "").startswith("22"):
        message = message.split(":")[0]
    where = [f"{label} {value}" for label, value in (("table", diag.table_name), ("column", diag.column_name),
                                                    ("constraint", diag.constraint_name)) if value]
    return f"{type(exc).__name__} [{diag.sqlstate}]: {message}" + (f" ({', '.join(where)})" if where else "")

if __name__ == "__main__":
    sys.exit(main())
