"""Database connection options shared by the bundle commands.

Either --dsn-env NAME (a libpq connection string in that environment variable) or the
--pg-* options. The password is read from a file, never from the command line. The
connection string is never printed.
"""

import os

import psycopg
from psycopg import sql

from .archive import BundleError


def add_connection_arguments(parser):
    group = parser.add_argument_group("database connection")
    group.add_argument("--dsn-env", metavar="NAME", help="environment variable holding a libpq connection string")
    group.add_argument("--pg-host", help="host (default: libpq default / PGHOST)")
    group.add_argument("--pg-port", type=int, help="port")
    group.add_argument("--pg-dbname", help="database name")
    group.add_argument("--pg-user", help="login (health_migrator for export-legacy and load)")
    group.add_argument("--pg-password-file", metavar="FILE", help="file holding the login password")


def connect(args):
    """Open a connection (autocommit off: every command runs in one transaction)."""
    params = {}
    conninfo = ""
    if args.dsn_env:
        conninfo = os.environ.get(args.dsn_env, "")
        if not conninfo:
            raise BundleError(f"environment variable {args.dsn_env} is empty or not set")
    for option, key in (("pg_host", "host"), ("pg_port", "port"), ("pg_dbname", "dbname"), ("pg_user", "user")):
        value = getattr(args, option)
        if value is not None:
            params[key] = value
    if args.pg_password_file:
        try:
            with open(args.pg_password_file, encoding="utf-8") as handle:
                params["password"] = handle.read().rstrip("\r\n")
        except OSError as exc:
            raise BundleError(f"database password file: {exc.strerror}") from None
    params.setdefault("application_name", "health-assist-bundle")
    try:
        conn = psycopg.connect(conninfo, autocommit=False, **params)
    except psycopg.Error as exc:
        # The message may name host and user but never the password.
        raise BundleError(f"cannot connect to the database: {str(exc).strip().splitlines()[0]}") from None
    with conn.cursor() as cur:
        # Bundles can be large: lift the login's statement timeout for this session only.
        cur.execute("SET statement_timeout = 0")
        cur.execute("SET idle_in_transaction_session_timeout = 0")
        cur.execute("SET client_encoding = 'UTF8'")
    conn.commit()
    return conn


def quote_table(name):
    """'schema.table' -> quoted identifier (names were validated against [a-z0-9_])."""
    schema, table = name.split(".")
    return sql.Identifier(schema, table)
