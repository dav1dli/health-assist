"""Database access: one login per purpose, lazy pools, and the database state check.

Logins (data-model.md §4): ``migrator``, ``agent``, ``web_read``, ``web_write`` and
``stats_writer``, each connecting as ``health_<login>`` with the password read from its
``HEALTH_DB_<LOGIN>_PASSWORD_FILE``. Read-only logins (``agent``, ``web_read``) also ask
for read-only sessions on the client side, as a second layer under the role setting.

Nothing here connects at import or construction time: ``Database`` creates a pool the
first time a login is used, so the web app starts even when PostgreSQL is down.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Literal

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from . import migrate
from .config import DB_LOGINS, ConfigError, Settings, read_secret

log = logging.getLogger(__name__)

READ_ONLY_LOGINS = frozenset({"agent", "web_read"})

DatabaseState = Literal["ok", "unavailable", "schema_empty", "schema_outdated"]

# SQLSTATEs meaning "the schema is not there": undefined_table, invalid_schema_name.
SCHEMA_MISSING_SQLSTATES = frozenset({"42P01", "3F000"})
QUERY_CANCELED = "57014"  # statement timeout
# OperationalError classes that concern one statement: query_canceled, deadlock_detected,
# serialization_failure, lock_not_available and program_limit_exceeded (with its subcodes).
STATEMENT_SQLSTATES = frozenset({QUERY_CANCELED, "40P01", "40001", "55P03", "54000", "54001", "54011", "54023"})


class DatabaseUnavailable(Exception):
    """The database cannot be reached or refused the login."""


def is_unavailable_error(exc: BaseException) -> bool:
    """True for failures that mean "cannot talk to the database" (connect, auth, lost
    connection, pool timeout), as opposed to errors in a statement. psycopg also reports a
    statement timeout, deadlock, lock timeout, serialization failure or program limit as
    ``OperationalError``; the database is up then."""
    if (getattr(exc, "sqlstate", None) or "") in STATEMENT_SQLSTATES:
        return False
    return isinstance(exc, (DatabaseUnavailable, PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError))


def _connection_kwargs(settings: Settings, login: str, application: str) -> dict:
    if login not in DB_LOGINS:
        raise ValueError(f"unknown database login {login}")
    setting = f"HEALTH_DB_{login.upper()}_PASSWORD_FILE"
    kwargs = {
        "host": settings.db_host,
        "port": settings.db_port,
        "dbname": settings.db_name,
        "user": f"health_{login}",
        "password": read_secret(settings.password_file(login), setting),
        "connect_timeout": settings.db_connect_timeout,
        "application_name": f"health-assist-{application}",
    }
    if login in READ_ONLY_LOGINS:
        kwargs["options"] = "-c default_transaction_read_only=on"
    return kwargs


def connect(settings: Settings, login: str, *, application: str = "cli", autocommit: bool = False) -> psycopg.Connection:
    """One direct connection (CLI, status checks). Raises DatabaseUnavailable when the
    server cannot be reached or rejects the login; ConfigError for a missing password file."""
    kwargs = _connection_kwargs(settings, login, application)
    try:
        return psycopg.connect(autocommit=autocommit, row_factory=dict_row, **kwargs)
    except psycopg.OperationalError as exc:
        # libpq messages name host and user, never the password; keep the first line only.
        first_line = (str(exc).strip().splitlines() or ["connection failed"])[0]
        raise DatabaseUnavailable(first_line) from None


class Database:
    """Lazily created connection pools, one per login, for a long-running process."""

    def __init__(self, settings: Settings, application: str = "web"):
        self.settings = settings
        self.application = application
        self._pools: dict[str, ConnectionPool] = {}
        self._lock = threading.Lock()

    def pool(self, login: str) -> ConnectionPool:
        """The pool of ``login``, created (without connecting) on first use."""
        with self._lock:
            pool = self._pools.get(login)
            if pool is None:
                try:
                    kwargs = _connection_kwargs(self.settings, login, self.application)
                except ConfigError:
                    log.error("database password file for %s is missing or unreadable", login)
                    raise DatabaseUnavailable("database credentials are not configured") from None
                kwargs["row_factory"] = dict_row
                pool = ConnectionPool(
                    kwargs=kwargs,
                    min_size=0,
                    max_size=self.settings.db_pool_max_size,
                    timeout=self.settings.db_connect_timeout,
                    check=ConnectionPool.check_connection,
                    name=f"{self.application}-{login}",
                    open=False,
                )
                pool.open(wait=False)
                self._pools[login] = pool
            return pool

    @contextmanager
    def connection(self, login: str) -> Iterator[psycopg.Connection]:
        """Borrow a connection; the transaction commits on success and rolls back on error."""
        with self.pool(login).connection() as conn:
            yield conn

    def close(self) -> None:
        with self._lock:
            pools, self._pools = list(self._pools.values()), {}
        for pool in pools:
            pool.close()


@dataclass(frozen=True)
class DatabaseStatus:
    """Result of ``classify``: the state, the newest applied version (if any) and the
    newest schema file."""

    state: DatabaseState
    schema_version: str | None
    latest_version: str


def classify(settings: Settings, login: str = "web_read") -> DatabaseStatus:
    """Connect once as ``login`` and report the database state:

    * ``unavailable``     cannot connect, login refused, or the check query failed;
    * ``schema_empty``    connected, but ``health.schema_migrations`` does not exist or is empty;
    * ``schema_outdated`` the newest applied version is not the newest schema file;
    * ``ok``              the newest applied version equals the newest schema file.
    """
    latest = migrate.latest_version(settings.resolved_schema_dir())
    try:
        with connect(settings, login, application="status", autocommit=True) as conn:
            return classify_connection(conn, latest)
    except (DatabaseUnavailable, ConfigError):
        return DatabaseStatus("unavailable", None, latest)
    except psycopg.Error as exc:
        log.warning("database status check failed: %s", type(exc).__name__)
        return DatabaseStatus("unavailable", None, latest)


def classify_connection(conn: psycopg.Connection, latest: str) -> DatabaseStatus:
    """``classify`` on an open connection (any login that may read schema_migrations)."""
    row = conn.execute("SELECT to_regclass('health.schema_migrations') IS NOT NULL AS present").fetchone()
    applied = None
    if row["present"]:
        applied = conn.execute("SELECT max(version) AS version FROM health.schema_migrations").fetchone()["version"]
    if not conn.autocommit:
        conn.rollback()
    if applied is None:
        return DatabaseStatus("schema_empty", None, latest)
    return DatabaseStatus("ok" if applied == latest else "schema_outdated", applied, latest)
