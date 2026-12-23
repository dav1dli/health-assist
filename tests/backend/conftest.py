"""Shared fixtures for the backend tests.

Unit tests need no database: the settings point at a closed port, and a fake principal
directory stands in for ``access.principals``. Integration tests (test_db_integration.py)
run only when HEALTH_TEST_DB_HOST is set, which tests/backend/run_backend_tests.sh does
after starting a throwaway PostgreSQL container. All data is synthetic.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src" / "backend"))

from health_assist.config import Settings  # noqa: E402
from health_assist.web.identity import Identity  # noqa: E402
from health_assist.web.principals import LOCAL_ADMIN, Principal  # noqa: E402

GOOGLE_TOKEN = "g" * 40
LOCAL_TOKEN = "l" * 40


class FakePrincipals:
    """In-memory principal directory: email -> Principal."""

    def __init__(self, table: dict[str, Principal] | None = None, unavailable: bool = False):
        self.table = table or {}
        self.unavailable = unavailable
        self.lookups = 0

    def lookup(self, identity: Identity):
        if identity.method == "local":
            return LOCAL_ADMIN
        self.lookups += 1
        if self.unavailable:
            from health_assist.db import DatabaseUnavailable
            raise DatabaseUnavailable("test: database down")
        return self.table.get(identity.name)


def _write_secret(path: Path, value: str) -> Path:
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def make_secrets_dir(directory: Path) -> Path:
    directory.mkdir(mode=0o700)
    _write_secret(directory / "proxy_token", GOOGLE_TOKEN)
    _write_secret(directory / "local_proxy_token", LOCAL_TOKEN)
    for login in ("migrator", "agent", "web_read", "web_write", "stats_writer", "intake_agent", "device_ingest"):
        _write_secret(directory / f"postgres_{login}_password", f"unit-test-{login}-password")
    return directory


@pytest.fixture
def secrets_dir(tmp_path) -> Path:
    return make_secrets_dir(tmp_path / "secrets")


@pytest.fixture
def base_env(secrets_dir) -> dict[str, str]:
    return make_base_env(secrets_dir)


def make_base_env(secrets_dir: Path) -> dict[str, str]:
    """Environment for an app whose database is down (closed port)."""
    env = {
        "HEALTH_DB_HOST": "127.0.0.1",
        "HEALTH_DB_PORT": "1",
        "HEALTH_DB_CONNECT_TIMEOUT": "1",
        "HEALTH_PROXY_TOKEN_FILE": str(secrets_dir / "proxy_token"),
        "HEALTH_LOCAL_PROXY_TOKEN_FILE": str(secrets_dir / "local_proxy_token"),
        "HEALTH_ALLOWED_HOSTS": "testserver",
    }
    for login in ("migrator", "agent", "web_read", "web_write", "stats_writer", "intake_agent", "device_ingest"):
        env[f"HEALTH_DB_{login.upper()}_PASSWORD_FILE"] = str(secrets_dir / f"postgres_{login}_password")
    return env


@pytest.fixture
def settings(base_env) -> Settings:
    return Settings.from_env(base_env)


def google_headers(email: str, token: str = GOOGLE_TOKEN) -> dict[str, str]:
    return {"X-Health-Auth-Method": "google", "X-Health-Subject": email, "X-Health-Proxy-Token": token}


def local_headers(name: str = "admin", token: str = LOCAL_TOKEN) -> dict[str, str]:
    return {"X-Health-Auth-Method": "local", "X-Health-Subject": name, "X-Health-Proxy-Token": token}


# ---- Throwaway database (integration tests) -------------------------------------------------
# Set by tests/backend/run_backend_tests.sh:
#   HEALTH_TEST_DB_HOST / HEALTH_TEST_DB_PORT   the throwaway server
#   HEALTH_TEST_SECRETS_DIR                     postgres_<login>_password files + postgres_superuser_password

HAS_TEST_DB = bool(os.environ.get("HEALTH_TEST_DB_HOST"))
LOGINS = ("migrator", "agent", "web_read", "web_write", "stats_writer", "intake_agent", "device_ingest")


def _test_secrets() -> Path:
    return Path(os.environ["HEALTH_TEST_SECRETS_DIR"])


def superuser(dbname: str) -> psycopg.Connection:
    password = (_test_secrets() / "postgres_superuser_password").read_text().strip()
    return psycopg.connect(host=os.environ["HEALTH_TEST_DB_HOST"], port=int(os.environ.get("HEALTH_TEST_DB_PORT", "5432")),
                           dbname=dbname, user="postgres", password=password, autocommit=True)


def create_test_database(base: dict[str, str]) -> dict[str, str]:
    """A new database holding only the roles (no schema); returns its environment."""
    name = f"ha_test_{uuid.uuid4().hex[:12]}"
    with superuser("postgres") as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    with superuser(name) as conn:
        conn.execute((ROOT / "src" / "db" / "roles.sql").read_text())
    env = {**base, "HEALTH_DB_HOST": os.environ["HEALTH_TEST_DB_HOST"],
           "HEALTH_DB_PORT": os.environ.get("HEALTH_TEST_DB_PORT", "5432"), "HEALTH_DB_NAME": name,
           "HEALTH_DB_CONNECT_TIMEOUT": "5"}
    for login in LOGINS:
        env[f"HEALTH_DB_{login.upper()}_PASSWORD_FILE"] = str(_test_secrets() / f"postgres_{login}_password")
    return env


def drop_test_database(env: dict[str, str]) -> None:
    with superuser("postgres") as conn:
        conn.execute(f'DROP DATABASE "{env["HEALTH_DB_NAME"]}" WITH (FORCE)')


@pytest.fixture
def fresh_db(base_env):
    """Environment for a new database holding only the roles (no schema)."""
    env = create_test_database(base_env)
    yield env
    drop_test_database(env)


def cli(env, *args):
    """Run ``python -m health_assist`` with only ``env``'s HEALTH_* settings."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    return subprocess.run([sys.executable, "-m", "health_assist", *args], capture_output=True, text=True,
                          env=environment, timeout=120)


def superuser_query(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        return conn.execute(query, params).fetchall()
