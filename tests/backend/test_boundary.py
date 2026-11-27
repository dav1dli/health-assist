"""Error envelope, Host/Origin checks, security headers, rate limits and write boundary."""

import psycopg
import pytest
from conftest import FakePrincipals, google_headers, local_headers
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from health_assist.config import Settings
from health_assist.web import create_app
from health_assist.web.authorization import require
from health_assist.web.limits import RateLimiter
from health_assist.web.principals import Principal

SECRET_DETAIL = "password=hunter2 row value 123-45-6789"

router = APIRouter(prefix="/api/test", dependencies=[require("reader")])


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


@router.get("/boom")
def boom():
    raise RuntimeError(SECRET_DETAIL)


@router.get("/boom-async")
async def boom_async():
    raise ValueError(SECRET_DETAIL)


@router.get("/db-error")
def db_error():
    raise psycopg.errors.UniqueViolation(SECRET_DETAIL)


@router.get("/db-down")
def db_down():
    raise psycopg.OperationalError(SECRET_DETAIL)


@router.get("/no-schema")
def no_schema():
    raise psycopg.errors.UndefinedTable(SECRET_DETAIL)


@router.post("/echo")
def echo(body: Body, request: Request):
    return {"name": body.name, "actor": request.state.caller.identity.key}


def make_client(settings, **kwargs):
    app = create_app(settings, principals=FakePrincipals({"r@example.com": Principal("reader", "default")}),
                     extra_routers=(router,), **kwargs)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def client(settings):
    with make_client(settings) as client:
        yield client


ADMIN = local_headers()


def assert_envelope(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    body = response.json()
    assert set(body) == {"error", "message"} and body["error"] == code
    assert SECRET_DETAIL not in response.text and "hunter2" not in response.text


@pytest.mark.parametrize("path", ["/api/test/boom", "/api/test/boom-async", "/api/test/db-error"])
def test_uncaught_exceptions_become_a_500_envelope_without_internals(client, path):
    assert_envelope(client.get(path, headers=ADMIN), 500, "internal_error")


def test_lost_database_is_503(client):
    assert_envelope(client.get("/api/test/db-down", headers=ADMIN), 503, "database_unavailable")


def test_missing_schema_is_409(client):
    assert_envelope(client.get("/api/test/no-schema", headers=ADMIN), 409, "schema_not_initialized")


def test_validation_error_envelope_names_fields_not_values(client):
    response = client.post("/api/test/echo", headers=ADMIN, json={"name": 1, "actor": SECRET_DETAIL})
    assert_envelope(response, 422, "invalid_request")
    assert "body.actor" in response.json()["message"]


def test_unknown_api_path_and_method(client):
    assert_envelope(client.get("/api/nope", headers=ADMIN), 404, "not_found")
    # A known path with an unsupported method falls through to the static mount: 404 envelope.
    assert_envelope(client.delete("/api/subjects", headers=ADMIN), 404, "not_found")


def test_actor_comes_from_the_identity(client):
    response = client.post("/api/test/echo", headers=google_headers("r@example.com"), json={"name": "x"})
    assert response.json() == {"name": "x", "actor": "google:r@example.com"}


def test_security_headers_on_success_and_error(client):
    for response in (client.get("/api/healthz"), client.get("/api/test/boom", headers=ADMIN),
                     client.get("/api/healthz", headers={"host": "evil.example"})):
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"


def test_host_allowlist(client):
    assert_envelope(client.get("/api/healthz", headers={"host": "evil.example"}), 421, "host_not_allowed")
    assert client.get("/api/healthz", headers={"host": "testserver:8443"}).status_code == 200


def test_host_with_port_entry_matches_only_that_port(base_env):
    settings = Settings.from_env({**base_env, "HEALTH_ALLOWED_HOSTS": "testserver:8443"})
    with make_client(settings) as client:
        assert client.get("/api/healthz", headers={"host": "testserver:8443"}).status_code == 200
        assert client.get("/api/healthz", headers={"host": "testserver:9999"}).status_code == 421


def test_origin_allowlist(client):
    assert client.get("/api/healthz", headers={"origin": "https://testserver"}).status_code == 200
    assert_envelope(client.get("/api/healthz", headers={"origin": "https://evil.example"}), 403, "origin_not_allowed")


def test_writes_require_json_and_a_bounded_body(base_env):
    settings = Settings.from_env({**base_env, "HEALTH_MAX_BODY_BYTES": "64"})
    with make_client(settings) as client:
        assert_envelope(client.post("/api/test/echo", headers=ADMIN, content=b"name=x"), 415, "json_required")
        assert_envelope(client.post("/api/test/echo", headers=ADMIN, json={"name": "x" * 100}), 413,
                        "request_too_large")
        assert client.post("/api/test/echo", headers=ADMIN, json={"name": "ok"}).status_code == 200


def test_rate_limits_are_per_identity(base_env):
    settings = Settings.from_env({**base_env, "HEALTH_WRITE_RATE_LIMIT": "2", "HEALTH_READ_RATE_LIMIT": "3"})
    with make_client(settings) as client:
        for _ in range(2):
            assert client.post("/api/test/echo", headers=ADMIN, json={"name": "x"}).status_code == 200
        limited = client.post("/api/test/echo", headers=ADMIN, json={"name": "x"})
        assert_envelope(limited, 429, "rate_limited")
        assert limited.headers["retry-after"] == "60"
        # Another identity is not affected.
        other = google_headers("r@example.com")
        assert client.post("/api/test/echo", headers=other, json={"name": "x"}).status_code == 200
        # Reads have their own, separate window.
        for _ in range(3):
            assert client.get("/api/me", headers=ADMIN).status_code == 200
        assert client.get("/api/me", headers=ADMIN).status_code == 429
        assert client.get("/api/me", headers=other).status_code == 200


def test_rate_limiter_window_slides():
    now = [0.0]
    limiter = RateLimiter(2, window=60, clock=lambda: now[0])
    assert limiter.allow("a") and limiter.allow("a") and not limiter.allow("a")
    now[0] = 61
    assert limiter.allow("a")


def test_app_starts_and_reports_unavailable_without_a_database(client):
    """Creating the app never connects; status says unavailable; data routes 503."""
    assert client.get("/api/healthz").json()["status"] == "alive"
    status = client.get("/api/status", headers=ADMIN).json()
    assert status["database"] == "unavailable" and status["schema_version"] is None
    assert_envelope(client.get("/api/subjects", headers=ADMIN), 503, "database_unavailable")
    me = client.get("/api/me", headers=ADMIN).json()
    assert me == {"identity": "admin", "auth_method": "local", "role": "admin", "subject": None}
