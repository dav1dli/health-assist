"""Role matrix, route-requirement startup check and subject scoping (no database)."""

import pytest
from conftest import FakePrincipals, google_headers, local_headers
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from health_assist.web import create_app
from health_assist.web.authorization import (
    Caller, api_routes, check_route_requirements, require, resolve_subject, resolve_subject_for, route_requirements)
from health_assist.web.errors import ApiError
from health_assist.web.identity import Identity
from health_assist.web.principals import Principal

reader_router = APIRouter(prefix="/api/test", dependencies=[require("reader")])
user_router = APIRouter(prefix="/api/test", dependencies=[require("user")])
admin_router = APIRouter(prefix="/api/test", dependencies=[require("admin")])


@reader_router.get("/reader")
def reader_route():
    return {"ok": True}


@user_router.post("/user")
def user_route():
    return {"ok": True}


@admin_router.get("/admin")
def admin_route():
    return {"ok": True}


@reader_router.get("/subject")
def subject_route(subject: str | None = Depends(resolve_subject)):
    return {"subject": subject}


PRINCIPALS = {
    "admin@example.com": Principal("admin", None),
    "user@example.com": Principal("user", "alex"),
    "reader@example.com": Principal("reader", "alex"),
}


@pytest.fixture
def client(settings):
    app = create_app(settings, principals=FakePrincipals(PRINCIPALS),
                     extra_routers=(reader_router, user_router, admin_router))
    with TestClient(app) as client:
        yield client


IDENTITIES = {
    "local": local_headers(),
    "google admin": google_headers("admin@example.com"),
    "user": google_headers("user@example.com"),
    "reader": google_headers("reader@example.com"),
    "unknown": google_headers("stranger@example.com"),
}

# identity -> (reader route, user route, admin route)
MATRIX = {
    "local": (200, 200, 200),
    "google admin": (200, 200, 200),
    "user": (200, 200, 403),
    "reader": (200, 403, 403),
    "unknown": (403, 403, 403),
}


@pytest.mark.parametrize("who", MATRIX)
def test_role_matrix(client, who):
    headers = IDENTITIES[who]
    got = (client.get("/api/test/reader", headers=headers).status_code,
           client.post("/api/test/user", headers=headers, json={}).status_code,
           client.get("/api/test/admin", headers=headers).status_code)
    assert got == MATRIX[who]


def test_unknown_identity_gets_no_access_code(client):
    response = client.get("/api/test/reader", headers=IDENTITIES["unknown"])
    assert response.json() == {"error": "no_access", "message": "This account has no access. Ask an administrator."}


@pytest.mark.parametrize("who", ["unknown", "reader", "local"])
def test_status_and_me_need_only_an_identity(client, who):
    assert client.get("/api/status", headers=IDENTITIES[who]).status_code == 200
    assert client.get("/api/me", headers=IDENTITIES[who]).status_code == 200


def test_me_reports_role_and_bound_subject(client):
    assert client.get("/api/me", headers=IDENTITIES["reader"]).json() == {
        "identity": "reader@example.com", "auth_method": "google", "role": "reader", "subject": "alex"}
    assert client.get("/api/me", headers=IDENTITIES["unknown"]).json()["role"] is None


def test_google_identity_while_database_down_gets_503_on_data_routes(settings):
    app = create_app(settings, principals=FakePrincipals(PRINCIPALS, unavailable=True), extra_routers=(reader_router,))
    with TestClient(app) as client:
        response = client.get("/api/test/reader", headers=IDENTITIES["reader"])
        assert response.status_code == 503 and response.json()["error"] == "database_unavailable"
        assert client.get("/api/me", headers=IDENTITIES["reader"]).json()["role"] is None


# ---- Subject scoping ------------------------------------------------------------------------

def test_reader_and_user_see_their_own_subject(client):
    for who in ("reader", "user"):
        assert client.get("/api/test/subject", headers=IDENTITIES[who]).json() == {"subject": "alex"}
        assert client.get("/api/test/subject?subject=alex", headers=IDENTITIES[who]).json() == {"subject": "alex"}


def test_reader_cannot_pick_another_subject(client):
    response = client.get("/api/test/subject?subject=default", headers=IDENTITIES["reader"])
    assert response.status_code == 403 and response.json()["error"] == "subject_forbidden"


def test_malformed_subject_parameter_is_a_validation_error(client):
    response = client.get("/api/test/subject?subject=Not%20Valid", headers=IDENTITIES["local"])
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request", "message": "Invalid request parameters: query.subject."}


def test_admin_subject_needs_the_database(client):
    # Admin subject resolution reads health.subjects; with the database down that is a 503.
    response = client.get("/api/test/subject", headers=IDENTITIES["local"])
    assert response.status_code == 503


def test_subject_never_comes_from_the_body(client):
    response = client.request("GET", "/api/test/subject", headers=IDENTITIES["reader"], json={"subject": "default"})
    assert response.json() == {"subject": "alex"}


def test_resolve_subject_for_bound_principal_needs_no_request():
    caller = Caller(Identity("google", "r@example.com"), Principal("reader", "alex"))
    assert resolve_subject_for(None, caller, None) == "alex"
    with pytest.raises(ApiError):
        resolve_subject_for(None, caller, "other")


# ---- Route requirement check ----------------------------------------------------------------

def test_route_without_requirement_fails_the_startup_check(settings):
    unguarded = APIRouter(prefix="/api/test")

    @unguarded.get("/open")
    def open_route():
        return {}

    with pytest.raises(RuntimeError, match="without an access requirement"):
        create_app(settings, principals=FakePrincipals(), extra_routers=(unguarded,))


def test_only_healthz_may_be_public(settings):
    public = APIRouter(prefix="/api/test", dependencies=[require("public")])

    @public.get("/public")
    def public_route():
        return {}

    with pytest.raises(RuntimeError, match="only /api/healthz may be public"):
        create_app(settings, principals=FakePrincipals(), extra_routers=(public,))


def test_every_registered_route_declares_a_requirement(settings):
    app = create_app(settings, principals=FakePrincipals())
    check_route_requirements(app)
    routes = {(method, path): route_requirements(dependant)
              for path, methods, dependant in api_routes(app) for method in methods}
    assert routes == {
        ("GET", "/api/healthz"): {"public"}, ("GET", "/api/status"): {"identified"},
        ("GET", "/api/me"): {"identified"}, ("GET", "/api/subjects"): {"reader"},
        ("GET", "/api/profile"): {"reader"}, ("GET", "/api/profile/history"): {"reader"},
        ("GET", "/api/profile/activity-goals"): {"reader"},
        ("POST", "/api/profile/entries"): {"user"}, ("POST", "/api/profile/activity-goals"): {"user"},
        ("PUT", "/api/profile/timezone"): {"user"}, ("PUT", "/api/profile/sex"): {"user"},
        ("GET", "/api/overview"): {"reader"}, ("GET", "/api/clinical/labs"): {"reader"},
        ("GET", "/api/clinical/labs/{metric}/history"): {"reader"},
        ("GET", "/api/clinical/labs/{metric}/summary"): {"reader"},
        ("GET", "/api/clinical/documents"): {"reader"}, ("GET", "/api/clinical/documents/{document_id}"): {"reader"},
        ("GET", "/api/clinical/documents/{document_id}/original"): {"reader"},
        # Wellbeing: every read requires reader, the manual body measurement user (test_wellbeing_unit.py).
        **{key: {"reader"} for key in routes if key[1].startswith("/api/wellbeing/") and key[0] == "GET"},
        ("POST", "/api/wellbeing/body/measurements"): {"user"},
        # Intake: reads require reader, writes user (test_intake_web.py).
        ("GET", "/api/intake/queue"): {"reader"}, ("GET", "/api/intake/documents/{upload_id}"): {"reader"},
        ("GET", "/api/intake/documents/{upload_id}/pages"): {"reader"},
        ("GET", "/api/intake/documents/{upload_id}/revisions/{number}"): {"reader"},
        ("GET", "/api/intake/documents/{upload_id}/original"): {"reader"},
        ("POST", "/api/intake/uploads"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/retry-extraction"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/draft-requests"): {"user"},
        ("POST", "/api/intake/draft-requests/{request_id}/cancel"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/proposals"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/decisions"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/file-unverified"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/discard"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/reopen"): {"user"},
        ("POST", "/api/intake/documents/{upload_id}/transcriptions"): {"user"},
        ("GET", "/api/intake/documents/{upload_id}/table"): {"reader"},
        ("POST", "/api/intake/documents/{upload_id}/table-draft"): {"user"},
        ("POST", "/api/intake/from-document/{document_id}"): {"user"},
        # Clinical stats and assay mapping: reads reader, writes user (test_clinical_stats.py).
        ("GET", "/api/clinical/stats"): {"reader"}, ("GET", "/api/clinical/mappings"): {"reader"},
        ("POST", "/api/clinical/mappings"): {"user"}, ("POST", "/api/clinical/mappings/auto"): {"user"},
        ("POST", "/api/clinical/mappings/{mapping_id}/versions/{version}/revoke"): {"user"},
        ("POST", "/api/clinical/metric-links"): {"user"}, ("POST", "/api/clinical/metric-links/{link_id}/revoke"): {"user"},
        # Every /api/admin route requires admin (listed in test_admin_unit.py).
        **{key: {"admin"} for key in routes if key[1].startswith("/api/admin/")},
    }


def test_check_ignores_non_api_routes():
    app = FastAPI()
    check_route_requirements(app)  # only the default (disabled) docs routes: nothing to check
