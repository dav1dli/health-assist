"""Integration tests against a throwaway PostgreSQL (synthetic data only).

Run by tests/backend/run_backend_tests.sh, which sets:

  HEALTH_TEST_DB_HOST / HEALTH_TEST_DB_PORT   the throwaway server
  HEALTH_TEST_SECRETS_DIR                     postgres_<login>_password files + postgres_superuser_password

Each test gets a new, empty database with only src/db/roles.sql applied (as the
superuser), so the migration runner is exercised from the bootstrap case every time.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
import pytest
from conftest import ROOT, google_headers, local_headers
from fastapi.testclient import TestClient

from health_assist import db, migrate
from health_assist.config import Settings
from health_assist.web import create_app
from health_assist.web.principals import DatabasePrincipals

pytestmark = pytest.mark.skipif(not os.environ.get("HEALTH_TEST_DB_HOST"),
                                reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOGINS = ("migrator", "agent", "web_read", "web_write", "stats_writer")


def _secrets() -> Path:
    return Path(os.environ["HEALTH_TEST_SECRETS_DIR"])


def _superuser(dbname: str) -> psycopg.Connection:
    password = (_secrets() / "postgres_superuser_password").read_text().strip()
    return psycopg.connect(host=os.environ["HEALTH_TEST_DB_HOST"], port=int(os.environ.get("HEALTH_TEST_DB_PORT", "5432")),
                           dbname=dbname, user="postgres", password=password, autocommit=True)


@pytest.fixture
def fresh_db(base_env):
    """Environment for a new database holding only the roles (no schema)."""
    name = f"ha_test_{uuid.uuid4().hex[:12]}"
    with _superuser("postgres") as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    with _superuser(name) as conn:
        conn.execute((ROOT / "src" / "db" / "roles.sql").read_text())
    env = {**base_env, "HEALTH_DB_HOST": os.environ["HEALTH_TEST_DB_HOST"],
           "HEALTH_DB_PORT": os.environ.get("HEALTH_TEST_DB_PORT", "5432"), "HEALTH_DB_NAME": name,
           "HEALTH_DB_CONNECT_TIMEOUT": "5"}
    for login in LOGINS:
        env[f"HEALTH_DB_{login.upper()}_PASSWORD_FILE"] = str(_secrets() / f"postgres_{login}_password")
    yield env
    with _superuser("postgres") as conn:
        conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def cli(env, *args):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    return subprocess.run([sys.executable, "-m", "health_assist", *args], capture_output=True, text=True,
                          env=environment, timeout=120)


def superuser_query(env, query, params=()):
    with _superuser(env["HEALTH_DB_NAME"]) as conn:
        return conn.execute(query, params).fetchall()


ADMIN = local_headers()


# ---- Migrations and status ------------------------------------------------------------------

def test_status_transitions_from_empty_to_ok(fresh_db):
    settings = Settings.from_env(fresh_db)
    assert db.classify(settings).state == "schema_empty"

    with TestClient(create_app(settings)) as client:
        assert client.get("/api/status", headers=ADMIN).json()["database"] == "schema_empty"
        # Read routes answer with empty results; Google accounts have no role yet.
        assert client.get("/api/subjects", headers=ADMIN).json() == {"subjects": []}
        assert client.get("/api/me", headers=ADMIN).json()["role"] == "admin"
        assert client.get("/api/me", headers=google_headers("someone@example.com")).json()["role"] is None

        result = cli(fresh_db, "db", "status")
        assert result.returncode == 0, result.stderr
        assert "database: schema_empty" in result.stdout and "pending: 001_baseline" in result.stdout

        result = cli(fresh_db, "db", "migrate")
        assert result.returncode == 0, result.stderr
        assert "applied: 001_baseline" in result.stdout

        status = client.get("/api/status", headers=ADMIN).json()
        assert status["database"] == "ok" and status["schema_version"] == "001_baseline"
        subjects = client.get("/api/subjects", headers=ADMIN).json()["subjects"]
        assert subjects == [{"subject_key": "default", "display_name": "Default", "is_default": True,
                             "home_timezone": "UTC"}]
        me = client.get("/api/me", headers=ADMIN).json()
        assert me["subject"] == "default" and [s["subject_key"] for s in me["subjects"]] == ["default"]

    result = cli(fresh_db, "db", "status")
    assert "database: ok" in result.stdout and "pending: none" in result.stdout
    assert "nothing to apply" in cli(fresh_db, "db", "migrate").stdout
    recorded = superuser_query(fresh_db, "SELECT version, sha256 FROM health.schema_migrations")
    baseline = migrate.discover(settings.resolved_schema_dir())[0]
    assert recorded == [(baseline.version, baseline.sha256)]


def _schema_copy(tmp_path) -> Path:
    directory = tmp_path / "schema"
    directory.mkdir()
    shutil.copy(ROOT / "src" / "db" / "schema" / "001_baseline.sql", directory)
    return directory


def test_outdated_schema_then_forward_migration(fresh_db, tmp_path):
    schema = _schema_copy(tmp_path)
    env = {**fresh_db, "HEALTH_SCHEMA_DIR": str(schema)}
    assert cli(env, "db", "migrate").returncode == 0
    (schema / "002_synthetic_extra.sql").write_text("CREATE TABLE health.synthetic_extra (id INTEGER);\n")
    settings = Settings.from_env(env)
    status = db.classify(settings)
    assert (status.state, status.schema_version, status.latest_version) == \
        ("schema_outdated", "001_baseline", "002_synthetic_extra")
    assert "pending: 002_synthetic_extra" in cli(env, "db", "status").stdout
    assert cli(env, "db", "migrate").returncode == 0
    assert db.classify(settings).state == "ok"


def test_failed_file_is_rolled_back(fresh_db, tmp_path):
    schema = _schema_copy(tmp_path)
    env = {**fresh_db, "HEALTH_SCHEMA_DIR": str(schema)}
    assert cli(env, "db", "migrate").returncode == 0
    (schema / "002_broken.sql").write_text("CREATE TABLE health.half_done (id INTEGER);\nSELECT no_such_function();\n")
    result = cli(env, "db", "migrate")
    assert result.returncode == 1 and "error: database" in result.stderr
    assert superuser_query(env, "SELECT to_regclass('health.half_done') IS NULL") == [(True,)]
    assert superuser_query(env, "SELECT count(*) FROM health.schema_migrations") == [(1,)]


def test_changed_checksum_is_refused(fresh_db, tmp_path):
    schema = _schema_copy(tmp_path)
    env = {**fresh_db, "HEALTH_SCHEMA_DIR": str(schema)}
    assert cli(env, "db", "migrate").returncode == 0
    with (schema / "001_baseline.sql").open("a") as handle:
        handle.write("\n-- edited after being applied\n")
    (schema / "002_synthetic_extra.sql").write_text("CREATE TABLE health.synthetic_extra (id INTEGER);\n")
    result = cli(env, "db", "migrate")
    assert result.returncode == 1 and "changed" in result.stderr
    assert superuser_query(env, "SELECT to_regclass('health.synthetic_extra') IS NULL") == [(True,)]
    status = cli(env, "db", "status")
    assert status.returncode == 1 and "CHANGED after being applied: 001_baseline" in status.stdout


def test_non_empty_database_without_bookkeeping_is_refused(fresh_db):
    with _superuser(fresh_db["HEALTH_DB_NAME"]) as conn:
        conn.execute("CREATE SCHEMA health AUTHORIZATION health_migrator")
    result = cli(fresh_db, "db", "migrate")
    assert result.returncode == 1 and "not empty" in result.stderr


def test_read_only_login_cannot_write(fresh_db):
    assert cli(fresh_db, "db", "migrate").returncode == 0
    settings = Settings.from_env(fresh_db)
    database = db.Database(settings)
    try:
        with database.connection("web_read") as conn:
            assert conn.execute("SHOW default_transaction_read_only").fetchone() == {"default_transaction_read_only": "on"}
        # The read-only check runs before the privilege check, so this proves the session mode.
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            with database.connection("web_read") as conn:
                conn.execute("INSERT INTO health.subjects (subject_key, display_name, created_by, updated_by) "
                             "VALUES ('x', 'X', 'test', 'test')")
    finally:
        database.close()


# ---- Subjects and access CLI ----------------------------------------------------------------

def test_subjects_commands(fresh_db):
    assert cli(fresh_db, "db", "migrate").returncode == 0

    result = cli(fresh_db, "subjects", "create", "alex", "--name", "Alex Example", "--timezone", "Europe/Berlin")
    assert result.returncode == 0, result.stderr
    assert "alex" in result.stdout and "Europe/Berlin" in result.stdout
    assert cli(fresh_db, "subjects", "rename", "alex", "Alex Renamed").returncode == 0
    assert cli(fresh_db, "subjects", "set-timezone", "alex", "America/New_York").returncode == 0
    assert cli(fresh_db, "subjects", "set-default", "alex").returncode == 0

    listing = cli(fresh_db, "subjects", "list")
    assert listing.returncode == 0 and "Alex Renamed" in listing.stdout
    rows = superuser_query(fresh_db, "SELECT subject_key, display_name, is_default, home_timezone, updated_by "
                                     "FROM health.subjects ORDER BY subject_key")
    actor = rows[0][4]
    assert actor.startswith("local:")
    assert rows == [("alex", "Alex Renamed", True, "America/New_York", actor),
                    ("default", "Default", False, "UTC", actor)]

    for args in (("create", "alex", "--name", "Again"),           # duplicate key
                 ("create", "Bad Key", "--name", "X"),            # invalid key
                 ("set-timezone", "alex", "Not/AZone"),           # invalid time zone
                 ("set-default", "nobody")):                      # unknown subject
        result = cli(fresh_db, "subjects", *args)
        assert result.returncode == 1 and result.stderr.startswith("error: database"), args


def test_access_commands_and_principal_lookup(fresh_db):
    assert cli(fresh_db, "db", "migrate").returncode == 0
    assert cli(fresh_db, "subjects", "create", "alex", "--name", "Alex").returncode == 0

    assert cli(fresh_db, "access", "grant", "admin@example.com", "--role", "admin", "--subject", "alex").returncode == 1
    assert cli(fresh_db, "access", "grant", "reader@example.com", "--role", "reader").returncode == 1
    result = cli(fresh_db, "access", "grant", "Reader@Example.com", "--role", "reader", "--subject", "alex")
    assert result.returncode == 0, result.stderr
    assert cli(fresh_db, "access", "grant", "admin@example.com", "--role", "admin").returncode == 0
    listing = cli(fresh_db, "access", "list").stdout
    assert "reader@example.com" in listing and "admin@example.com" in listing

    settings = Settings.from_env({**fresh_db, "HEALTH_PRINCIPAL_CACHE_SECONDS": "60"})
    with TestClient(create_app(settings)) as client:
        principals: DatabasePrincipals = client.app.state.principals
        reader = google_headers("reader@example.com")
        me = client.get("/api/me", headers=reader).json()
        assert (me["role"], me["subject"], "subjects" in me) == ("reader", "alex", False)
        assert client.get("/api/subjects", headers=reader).json()["subjects"][0]["subject_key"] == "alex"
        assert len(client.get("/api/subjects", headers=reader).json()["subjects"]) == 1
        assert principals.queries == 1  # later lookups came from the cache

        admin = google_headers("admin@example.com")
        assert client.get("/api/me", headers=admin).json()["subject"] == "default"
        assert client.get("/api/me?subject=alex", headers=admin).json()["subject"] == "alex"
        missing = client.get("/api/me?subject=nobody", headers=admin)
        assert missing.status_code == 404 and missing.json()["error"] == "subject_not_found"
        assert len(client.get("/api/subjects", headers=admin).json()["subjects"]) == 2
        assert client.get("/api/subjects?subject=default", headers=reader).status_code == 200  # param ignored here

        result = cli(fresh_db, "access", "revoke", "reader@example.com")
        assert result.returncode == 0, result.stderr
        assert client.get("/api/me", headers=reader).json()["role"] == "reader"  # still cached
        principals.clear()
        assert client.get("/api/me", headers=reader).json()["role"] is None
        assert client.get("/api/subjects", headers=reader).status_code == 403

    assert "reader@example.com" not in cli(fresh_db, "access", "list").stdout
    assert "reader@example.com" in cli(fresh_db, "access", "list", "--all").stdout
    events = superuser_query(fresh_db, "SELECT e.event, e.enabled, e.actor FROM access.principal_events e "
                                       "JOIN access.principals p ON p.id = e.principal_id "
                                       "WHERE p.identity = 'reader@example.com' ORDER BY e.id")
    assert [(e, enabled) for e, enabled, _ in events] == [("created", True), ("updated", False)]
    assert all(actor.startswith("local:") for _, _, actor in events)
    assert cli(fresh_db, "access", "revoke", "nobody@example.com").returncode == 1
