"""Shared fixtures for the backend tests.

Unit tests need no database: the settings point at a closed port, and a fake principal
directory stands in for ``access.principals``. Integration tests (test_db_integration.py)
run only when HEALTH_TEST_DB_HOST is set, which tests/backend/run_backend_tests.sh does
after starting a throwaway PostgreSQL container. All data is synthetic.
"""

from __future__ import annotations

import sys
from pathlib import Path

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


@pytest.fixture
def secrets_dir(tmp_path) -> Path:
    directory = tmp_path / "secrets"
    directory.mkdir(mode=0o700)
    _write_secret(directory / "proxy_token", GOOGLE_TOKEN)
    _write_secret(directory / "local_proxy_token", LOCAL_TOKEN)
    for login in ("migrator", "agent", "web_read", "web_write", "stats_writer"):
        _write_secret(directory / f"postgres_{login}_password", f"unit-test-{login}-password")
    return directory


@pytest.fixture
def base_env(secrets_dir) -> dict[str, str]:
    """Environment for an app whose database is down (closed port)."""
    env = {
        "HEALTH_DB_HOST": "127.0.0.1",
        "HEALTH_DB_PORT": "1",
        "HEALTH_DB_CONNECT_TIMEOUT": "1",
        "HEALTH_PROXY_TOKEN_FILE": str(secrets_dir / "proxy_token"),
        "HEALTH_LOCAL_PROXY_TOKEN_FILE": str(secrets_dir / "local_proxy_token"),
        "HEALTH_ALLOWED_HOSTS": "testserver",
    }
    for login in ("migrator", "agent", "web_read", "web_write", "stats_writer"):
        env[f"HEALTH_DB_{login.upper()}_PASSWORD_FILE"] = str(secrets_dir / f"postgres_{login}_password")
    return env


@pytest.fixture
def settings(base_env) -> Settings:
    return Settings.from_env(base_env)


def google_headers(email: str, token: str = GOOGLE_TOKEN) -> dict[str, str]:
    return {"X-Health-Auth-Method": "google", "X-Health-Subject": email, "X-Health-Proxy-Token": token}


def local_headers(name: str = "admin", token: str = LOCAL_TOKEN) -> dict[str, str]:
    return {"X-Health-Auth-Method": "local", "X-Health-Subject": name, "X-Health-Proxy-Token": token}
