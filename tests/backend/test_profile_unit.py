"""Profile slice without a database: age rule, request models, role checks before any query."""

from datetime import date

import pytest
from conftest import FakePrincipals, google_headers, local_headers
from fastapi.testclient import TestClient

from health_assist import profile
from health_assist.cli import build_parser
from health_assist.web import create_app
from health_assist.web.principals import Principal

PRINCIPALS = {
    "admin@example.com": Principal("admin", None),
    "user@example.com": Principal("user", "alex"),
    "reader@example.com": Principal("reader", "alex"),
}
USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")
UNKNOWN = google_headers("stranger@example.com")

READS = ("/api/profile", "/api/profile/history", "/api/profile/activity-goals")
WRITES = (
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": "1980-01-01", "expected_revision": 0}),
    ("POST", "/api/profile/activity-goals", {"move_kcal": 300, "steps": 9000, "expected_revision": 0}),
    ("PUT", "/api/profile/timezone", {"home_timezone": "Europe/Berlin"}),
)


@pytest.fixture
def client(settings):
    # The database is down (closed port): anything that reaches a query answers 503.
    with TestClient(create_app(settings, principals=FakePrincipals(PRINCIPALS))) as client:
        yield client


# ---- Age ------------------------------------------------------------------------------------

@pytest.mark.parametrize("birth, today, age", [
    (date(1990, 5, 17), date(2026, 5, 17), 36),   # birthday today
    (date(1990, 5, 17), date(2026, 5, 16), 35),   # day before
    (date(1990, 5, 17), date(2026, 5, 18), 36),
    (date(1990, 12, 31), date(2027, 1, 1), 36),   # across the year end
    (date(2000, 2, 29), date(2025, 2, 28), 24),   # non-leap year: not yet on 28 February
    (date(2000, 2, 29), date(2025, 3, 1), 25),    # ... reached on 1 March
    (date(2000, 2, 29), date(2028, 2, 29), 28),   # leap year: on the day
    (date(2000, 2, 29), date(2028, 2, 28), 27),
    (date(2026, 11, 27), date(2026, 11, 27), 0),  # born today
])
def test_age_on(birth, today, age):
    assert profile.age_on(birth, today) == age


def test_age_of_a_future_birth_date_is_unknown():
    assert profile.age_on(date(2026, 11, 28), date(2026, 11, 27)) is None


def test_defaults_are_defined_once():
    empty = profile.empty_profile()
    assert empty["activity_goals"] == {"revision": 0, **profile.DEFAULT_ACTIVITY_GOALS, "is_default": True,
                                       "recorded_at": None, "recorded_by": None}
    assert profile.DEFAULT_ACTIVITY_GOALS == {"move_kcal": 230, "steps": 10000}


# ---- Role checks happen before any database work --------------------------------------------

@pytest.mark.parametrize("path", READS)
def test_unknown_identity_cannot_read(client, path):
    response = client.get(path, headers=UNKNOWN)
    assert response.status_code == 403 and response.json()["error"] == "no_access"


@pytest.mark.parametrize("method, path, body", WRITES)
def test_reader_cannot_write(client, method, path, body):
    response = client.request(method, path, headers=READER, json=body)
    assert response.status_code == 403 and response.json()["error"] == "forbidden"
    response = client.request(method, path, headers=UNKNOWN, json=body)
    assert response.status_code == 403 and response.json()["error"] == "no_access"


@pytest.mark.parametrize("method, path, body", WRITES)
def test_user_cannot_write_another_subject(client, method, path, body):
    response = client.request(method, path + "?subject=default", headers=USER, json=body)
    assert response.status_code == 403 and response.json()["error"] == "subject_forbidden"


@pytest.mark.parametrize("path", READS)
def test_reader_cannot_read_another_subject(client, path):
    response = client.get(path + "?subject=default", headers=READER)
    assert response.status_code == 403 and response.json()["error"] == "subject_forbidden"


@pytest.mark.parametrize("method, path, body", WRITES)
def test_allowed_write_reaches_the_database(client, method, path, body):
    # Authorization and validation passed; the closed database port answers 503.
    response = client.request(method, path, headers=USER, json=body)
    assert response.status_code == 503 and response.json()["error"] == "database_unavailable"


# ---- Request models -------------------------------------------------------------------------

@pytest.mark.parametrize("method, path, body", [
    # unknown fields, including attempts to choose the actor or the subject
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": None, "expected_revision": 0, "actor": "x"}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": None, "expected_revision": 0,
                                      "subject": "default"}),
    ("POST", "/api/profile/activity-goals", {"move_kcal": 1, "steps": 1, "expected_revision": 0, "recorded_by": "x"}),
    ("PUT", "/api/profile/timezone", {"home_timezone": "UTC", "subject_key": "default"}),
    # kind mismatch and missing fields
    ("POST", "/api/profile/entries", {"kind": "birth_date", "height_cm": 180, "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "height", "height_cm": 180, "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "weight", "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "expected_revision": 0}),  # clearing must be explicit
    ("POST", "/api/profile/activity-goals", {"move_kcal": 1, "steps": 1}),
    # types
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": 315532800, "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": "1980-1-1", "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": "1980-02-30", "expected_revision": 0}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": None, "expected_revision": "0"}),
    ("POST", "/api/profile/entries", {"kind": "birth_date", "birth_date": None, "expected_revision": -1}),
    ("POST", "/api/profile/entries", {"kind": "height", "height_cm": "NaN", "effective_date": "2020-01-01",
                                      "expected_revision": 0}),
    ("POST", "/api/profile/activity-goals", {"move_kcal": True, "steps": 1, "expected_revision": 0}),
    ("POST", "/api/profile/activity-goals", {"move_kcal": 2 ** 40, "steps": 1, "expected_revision": 0}),
    ("PUT", "/api/profile/timezone", {"home_timezone": ""}),
    ("PUT", "/api/profile/timezone", {"home_timezone": "x" * 65}),
])
def test_malformed_bodies_are_rejected(client, method, path, body):
    response = client.request(method, path, headers=USER, json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_muscle_mass_is_not_a_profile_route(client, method):
    # Migration 003: muscle mass is a body measurement, not a profile attribute.
    body = {"day": "2024-01-01", "mass_kg": 30, "expected_revision": 0} if method == "POST" else None
    assert client.request(method, "/api/profile/muscle-mass", headers=USER, json=body).status_code == 404


@pytest.mark.parametrize("query", ["table=other", "table=muscle_mass", "before=0", "limit=0", "limit=101"])
def test_malformed_history_parameters(client, query):
    assert client.get(f"/api/profile/history?{query}", headers=READER).status_code == 422


def test_local_admin_needs_the_database_for_its_subject(client):
    assert client.get("/api/profile", headers=local_headers()).status_code == 503


# ---- CLI ------------------------------------------------------------------------------------

def test_cli_write_commands_offer_subject_and_expected_revision():
    _, parsers = build_parser()
    for name in ("set-birth-date", "set-height", "clear-height", "set-goals"):
        text = parsers[f"profile {name}"].format_help()
        assert "--subject" in text and "--expected-revision" in text and "conflict" in text, name
    assert "--subject" in parsers["profile set-timezone"].format_help()
    assert "profile set-muscle-mass" not in parsers


@pytest.mark.parametrize("args", [
    ["profile", "set-birth-date"],                              # value or --clear required
    ["profile", "set-birth-date", "1980-01-01", "--clear"],     # not both
    ["profile", "set-birth-date", "1980-1-1"],
    ["profile", "set-height", "abc"],
    ["profile", "set-height", "180", "--expected-revision", "-1"],
    ["profile", "set-goals", "--move-kcal", "300"],
    ["profile", "history", "--limit", "101"],
    ["profile", "history", "--table", "weights"],
])
def test_cli_rejects_bad_arguments(args):
    parser, _ = build_parser()
    with pytest.raises(SystemExit) as raised:
        parser.parse_args(args)
    assert raised.value.code == 2
