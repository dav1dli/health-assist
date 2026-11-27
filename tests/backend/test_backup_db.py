"""`backup create` / `backup list` and the backup part of the system status against the
throwaway database (synthetic data only)."""

from __future__ import annotations

import time

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, local_headers, make_base_env,
                      make_secrets_dir, superuser, superuser_query)
from fastapi.testclient import TestClient

from health_assist import backup
from health_assist.bundle import archive
from health_assist.config import Settings
from health_assist.web import create_app

pytestmark = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    root = tmp_path_factory.mktemp("backup")
    environment = create_test_database(make_base_env(make_secrets_dir(root / "s")))
    (root / "backups").mkdir()
    (root / "deploy").mkdir(mode=0o700)
    (root / "deploy" / "backup_password").write_text("synthetic backup password\n")
    (root / "deploy" / "backup_password").chmod(0o600)
    (root / "deploy" / "medical_api_token").write_text("m" * 48 + "\n")
    (root / "deploy" / "postgres_migrator_password").write_text("never carried\n")
    (root / "docs" / "lab").mkdir(parents=True)
    (root / "docs" / "lab" / "report.md").write_text("# Synthetic report\n")
    environment.update(HEALTH_BACKUP_DIR=str(root / "backups"), HEALTH_SECRETS_DIR=str(root / "deploy"),
                       HEALTH_BACKUP_PASSWORD_FILE=str(root / "deploy" / "backup_password"),
                       HEALTH_DOCUMENTS_DIR=str(root / "docs"), HEALTH_BACKUP_MIN_FREE_MB="1")
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        yield environment
    finally:
        drop_test_database(environment)


def status(env):
    app = create_app(Settings.from_env({**env, "HEALTH_ALLOWED_HOSTS": "testserver"}))
    with TestClient(app) as client:
        response = client.get("/api/admin/system-status", headers=local_headers())
    assert response.status_code == 200
    return response.json()["backup"]


def test_no_backup_yet(env):
    body = status(env)
    assert body["status"] == "never" and body["last_backup_at"] is None


def test_refused_without_free_space(env):
    result = cli(env, "backup", "create", "--min-free-mb", str(10 ** 9))
    assert result.returncode == 1 and "not enough free space" in result.stderr
    assert backup.backup_files(Settings.from_env(env).backup_dir) == []
    body = status(env)
    assert body["status"] == "failed" and body["last_error"] == "insufficient_space" and body["last_backup_at"] is None


def test_backup_retention_and_status(env, tmp_path):
    settings = Settings.from_env(env)
    names = []
    for _ in range(3):
        result = cli(env, "backup", "create", "--keep", "2")
        assert result.returncode == 0, result.stderr
        assert "contents:" in result.stdout and "1 files, 1 secrets" in result.stdout
        names.append(result.stdout.split("backup written: ")[1].split(" ")[0])
        time.sleep(1.1)
    files = [path.name for path in backup.backup_files(settings.backup_dir)]
    assert files == names[1:], "the oldest backup is deleted after the third succeeded"
    newest = settings.backup_dir / names[-1]
    assert newest.stat().st_mode & 0o777 == 0o600
    assert b"Synthetic report" not in newest.read_bytes()  # encrypted

    rows = superuser_query(env, "SELECT result, file_name, size_bytes, sha256, kept, deleted, recorded_by "
                                "FROM ops.backups WHERE result = 'succeeded' ORDER BY id")
    assert [row[1] for row in rows] == names and rows[-1][4] == 2 and rows[-1][5] == 1
    assert rows[-1][2] == newest.stat().st_size and rows[-1][3] == backup._sha256(newest)
    assert rows[-1][6].startswith("local:")

    body = status(env)
    assert body["status"] == "ok" and body["file_name"] == names[-1] and body["sha256"] == rows[-1][3]
    assert body["size_bytes"] == rows[-1][2] and body["last_result"] == "succeeded"

    with archive.BundleReader(str(newest), b"synthetic backup password") as reader:
        manifest = reader.verify()
    assert [secret["name"] for secret in manifest["secrets"]] == ["medical_api_token"]
    assert [item["path"] for item in manifest["files"]] == ["lab/report.md"]
    assert "ops.backups" not in {table["name"] for table in manifest["tables"]}

    listing = cli(env, "backup", "list")
    assert listing.returncode == 0 and names[-1] in listing.stdout and "insufficient_space" in listing.stdout


def test_free_space_rule_uses_the_last_backup():
    assert backup.required_free_bytes(0, 1024) == 1024 * backup.MIB
    assert backup.required_free_bytes(2000 * backup.MIB, 1024) == 6000 * backup.MIB


def test_unsafe_password_file_is_refused(env, tmp_path):
    loose = tmp_path / "pw"
    loose.write_text("synthetic backup password\n")
    loose.chmod(0o644)
    result = cli({**env, "HEALTH_BACKUP_PASSWORD_FILE": str(loose)}, "backup", "create")
    assert result.returncode == 1 and "group or others" in result.stderr


def test_schema_without_backup_table_reports_unknown(tmp_path):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        with superuser(environment["HEALTH_DB_NAME"]) as conn:
            conn.execute("DROP TABLE ops.backups")
        body = status(environment)
        assert body["status"] == "unknown" and "db migrate" in body["note"]
    finally:
        drop_test_database(environment)
