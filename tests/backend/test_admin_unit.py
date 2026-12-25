"""Admin slice without a database: role matrix of every admin route, legacy paths,
system status while the database is down, and registry/schema consistency."""

from __future__ import annotations

import re
import uuid

import pytest
from conftest import ROOT, FakePrincipals, google_headers, local_headers
from fastapi.testclient import TestClient

from health_assist import jobs, migrate, operations, validation
from health_assist.bundle import tables as bundle_tables
from health_assist.bundle.archive import (BUNDLE_COMPATIBLE_MIGRATIONS, LAYOUT_COMPATIBLE_MIGRATIONS,
                                          TABLE_ADDING_MIGRATIONS, TABLE_REMOVING_MIGRATIONS)
from health_assist.web import create_app
from health_assist.web.authorization import api_routes, route_requirements
from health_assist.web.principals import Principal

PRINCIPALS = {
    "admin@example.com": Principal("admin", None),
    "user@example.com": Principal("user", "alex"),
    "reader@example.com": Principal("reader", "alex"),
}
REFUSED = {
    "user": google_headers("user@example.com"),
    "reader": google_headers("reader@example.com"),
    "unknown": google_headers("stranger@example.com"),
}
EXPECTED_ADMIN_ROUTES = {
    ("GET", "/api/admin/system-status"), ("GET", "/api/admin/jobs"), ("GET", "/api/admin/jobs/{job_id}"),
    ("POST", "/api/admin/jobs"), ("POST", "/api/admin/jobs/{job_id}/cancel"),
    ("GET", "/api/admin/documents/{document_id}/deletion"), ("POST", "/api/admin/documents/{document_id}/delete"),
    ("GET", "/api/admin/access/principals"), ("POST", "/api/admin/access/principals"),
    ("PATCH", "/api/admin/access/principals/{principal_id}"), ("GET", "/api/admin/access/events"),
    ("POST", "/api/admin/subjects"), ("PATCH", "/api/admin/subjects/{subject_key}"),
    ("POST", "/api/admin/subjects/{subject_key}/default"),
    ("GET", "/api/admin/device-sync"), ("PUT", "/api/admin/device-sync/settings"),
    ("POST", "/api/admin/device-sync/connections"), ("GET", "/api/admin/device-sync/connections/{connection_id}/types"),
    ("POST", "/api/admin/device-sync/connections/{connection_id}/token"),
    ("POST", "/api/admin/device-sync/connections/{connection_id}/revoke"),
}
PATH_VALUES = {"connection_id": "1", "job_id": str(uuid.uuid4()), "document_id": "1", "principal_id": "1", "subject_key": "alex",
               "upload_id": str(uuid.uuid4())}


@pytest.fixture
def app(settings):
    return create_app(settings, principals=FakePrincipals(PRINCIPALS))


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


def admin_routes(app) -> list[tuple[str, str, object]]:
    found = []
    for path, methods, dependant in api_routes(app):
        if path.startswith("/api/admin"):
            for method in methods - {"HEAD"}:
                found.append((method, path, dependant))
    return found


def concrete(path: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: PATH_VALUES[m.group(1)], path)


def send(client, method: str, path: str, headers: dict):
    return client.request(method, concrete(path), headers=headers, json={} if method != "GET" else None)


def test_every_admin_route_requires_admin_and_is_known(app):
    routes = admin_routes(app)
    assert {(method, path) for method, path, _ in routes} == EXPECTED_ADMIN_ROUTES
    for method, path, dependant in routes:
        assert route_requirements(dependant) == {"admin"}, (method, path)


@pytest.mark.parametrize("who", REFUSED)
def test_admin_routes_refuse_user_reader_and_unknown(app, client, who):
    expected = "no_access" if who == "unknown" else "forbidden"
    for method, path, _ in admin_routes(app):
        response = send(client, method, path, REFUSED[who])
        assert response.status_code == 403 and response.json()["error"] == expected, (who, method, path)


@pytest.mark.parametrize("headers", [local_headers(), google_headers("admin@example.com")], ids=["local", "google"])
def test_admin_routes_admit_admins(app, client, headers):
    # The database is down (closed port): admins pass authorization and then get 503, a
    # validation error for the empty body, or (system status) a 200 report.
    for method, path, _ in admin_routes(app):
        response = send(client, method, path, headers)
        assert response.status_code not in (401, 403), (method, path, response.text)


def test_system_status_while_database_down(client):
    response = client.get("/api/admin/system-status", headers=local_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["database"]["state"] == "unavailable"
    assert body["database"]["latest_schema_file"] == migrate.latest_version(ROOT / "src" / "db" / "schema")
    assert body["migrations"] is None and body["jobs"] is None and body["phones"] is None
    assert body["backup"]["status"] == "unknown" and body["backup"]["last_backup_at"] is None
    assert body["backup"]["note"] == "database unavailable"


@pytest.mark.parametrize("path", ["/api/review/documents/abc/decision",
                                  f"/api/admin/intake/documents/{uuid.uuid4()}/decision"])
def test_legacy_decision_paths_are_404(client, path):
    response = client.post(path, headers=local_headers(), json={"decision": "accept"})
    assert response.status_code == 404 and response.json()["error"] == "not_found"


def test_job_request_body_is_strict(client):
    headers = local_headers()
    base = {"kind": "database_check", "reason": "synthetic check", "confirmed": True,
            "request_id": str(uuid.uuid4())}
    for body in ({**base, "confirmed": False}, {**base, "kind": "import_clinical"}, {**base, "reason": "abc"},
                 {**base, "request_id": "not-a-uuid"}, {**base, "subject": "alex"}):
        response = client.post("/api/admin/jobs", headers=headers, json=body)
        assert response.status_code == 422, body
    response = client.post("/api/admin/jobs?subject=alex", headers=headers, json=base)
    assert response.status_code == 400 and response.json()["error"] == "invalid_job_request"


def test_registry_matches_requestable_and_schema_kinds():
    # intake_extract is queued by uploads, never requested by an operator.
    assert set(jobs.REGISTRY) == set(operations.REQUESTABLE_KINDS) | {"intake_extract"}
    latest = (ROOT / "src" / "db" / "schema" / "007_intake_write.sql").read_text()
    kinds = re.search(r"CONSTRAINT jobs_kind_known\s+CHECK \(kind IN \(([^)]*)\)\)", latest, re.S).group(1)
    assert set(jobs.REGISTRY) <= {k.strip(" '\n") for k in kinds.split(",")}


def test_validation_checks_are_generic():
    text = " ".join(check.offenders + check.description for check in validation.CHECKS)
    assert "lab." not in text and "count(*) =" not in text  # no metric names, no expected counts
    assert len({check.name for check in validation.CHECKS}) == len(validation.CHECKS)


def test_every_schema_file_is_classified_for_bundles():
    # Tripwire: a new migration must decide whether bundles keep the 001_baseline layout
    # (then list it in LAYOUT_COMPATIBLE_MIGRATIONS), only remove carried tables (list it in
    # TABLE_REMOVING_MIGRATIONS and tables.REMOVED_TABLES), only add carried tables (list it in
    # TABLE_ADDING_MIGRATIONS and tables.ADDED_TABLES) or need a new bundle schema.
    versions = [f.version for f in migrate.discover(ROOT / "src" / "db" / "schema")]
    assert versions == list(BUNDLE_COMPATIBLE_MIGRATIONS)
    groups = (set(LAYOUT_COMPATIBLE_MIGRATIONS), set(TABLE_REMOVING_MIGRATIONS), set(TABLE_ADDING_MIGRATIONS))
    assert sum(len(g) for g in groups) == len(set().union(*groups))
    removed = {table: version for version, names in TABLE_REMOVING_MIGRATIONS.items() for table in names}
    assert removed == bundle_tables.REMOVED_TABLES
    assert set(removed) <= set(bundle_tables.CARRIED_TABLES)
    added = {table: version for version, names in TABLE_ADDING_MIGRATIONS.items() for table in names}
    assert added == bundle_tables.ADDED_TABLES
    assert set(added) <= set(bundle_tables.LOAD_ORDER)
    for version, names in TABLE_ADDING_MIGRATIONS.items():  # the migration really creates them
        text = next(f for f in migrate.discover(ROOT / "src" / "db" / "schema") if f.version == version).path.read_text()
        assert all(f"CREATE TABLE {name} (" in text for name in names)


def test_migration_003_removes_only_muscle_mass():
    text = (ROOT / "src" / "db" / "schema" / "003_profile_without_muscle_mass.sql").read_text()
    statements = [line for line in text.splitlines() if line.startswith(("DROP", "ALTER", "CREATE", "DELETE"))]
    assert statements == ["DROP FUNCTION profile.add_muscle_mass(TEXT, DATE, NUMERIC, BIGINT, TEXT);",
                          "DROP TABLE profile.muscle_mass_entries;",
                          "DELETE FROM ops.lock_ids WHERE name = 'profile_muscle_mass';"]
    assert "refusing to drop" in text  # never drops recorded values


def test_refresh_wellbeing_handler_rejects_bad_requests():
    class Ctx:
        settings = None
        conn = None

    for job in ({"subject_key": None, "params": {"metric": "all"}},
                {"subject_key": "default", "params": {"metric": "nonsense"}},
                {"subject_key": "default", "params": {"metric": "sleep", "start": "2024-02-01", "end": "2024-01-01"}}):
        ctx = Ctx()
        ctx.job = job
        with pytest.raises(jobs.JobFailed) as failure:
            jobs.refresh_wellbeing(ctx)
        assert failure.value.error_code == "validation_failed"
