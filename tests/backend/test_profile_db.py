"""Profile slice against the throwaway database (synthetic data only).

One database per module, migrated once; tests that need a clean profile create their
own subject. Principals (all synthetic):

| Identity                | Role   | Subject |
|-------------------------|--------|---------|
| local admin             | admin  | all     |
| admin@example.com       | admin  | all     |
| user@example.com        | user   | alex    |
| reader@example.com      | reader | alex    |
| stranger@example.com    | none   |         |
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, local_headers,
                      make_base_env, make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient

from health_assist.config import Settings
from health_assist.web import create_app

pytestmark = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOCAL = local_headers()
ADMIN = google_headers("admin@example.com")
USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")
UNKNOWN = google_headers("stranger@example.com")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("profile") / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        superuser_query(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex"),
                                     ("reader@example.com", "reader", "alex")):
            superuser_query(environment, "SELECT access.create_principal('google', %s, %s, %s, 'test')",
                            (email, role, subject))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def client(env):
    # Many writes per minute from the same identities: lift the per-identity limits.
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as client:
        yield client


def new_subject(env, timezone: str = "UTC") -> str:
    key = f"s-{uuid.uuid4().hex[:10]}"
    superuser_query(env, "SELECT health.create_subject(%s, 'Synthetic', %s, 'test')", (key, timezone))
    return key


def db_today(env, timezone: str = "UTC") -> date:
    return superuser_query(env, "SELECT (now() AT TIME ZONE %s)::date", (timezone,))[0][0]


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


# ---- Defaults -------------------------------------------------------------------------------

def test_defaults_when_nothing_is_set(env, client):
    key = new_subject(env)
    body = ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))
    assert body == {
        "subject": key, "display_name": "Synthetic", "is_default": False, "home_timezone": "UTC",
        "today": db_today(env).isoformat(), "revision": 0, "birth_date": None, "height": None,
        "muscle_mass": {"revision": 0, "latest": None},
        "activity_goals": {"revision": 0, "move_kcal": 230, "steps": 10000, "is_default": True,
                           "recorded_at": None, "recorded_by": None},
    }
    assert ok(client.get(f"/api/profile/activity-goals?subject={key}", headers=LOCAL)) == body["activity_goals"]
    assert ok(client.get(f"/api/profile/muscle-mass?subject={key}", headers=LOCAL)) == \
        {"revision": 0, "day": None, "entry": None}
    assert ok(client.get(f"/api/profile/history?subject={key}", headers=LOCAL)) == \
        {"table": "entries", "revision": 0, "items": [], "next_cursor": None}


def test_admin_without_subject_sees_the_default_subject(client):
    assert ok(client.get("/api/profile", headers=ADMIN))["subject"] == "default"
    missing = client.get("/api/profile?subject=nobody", headers=ADMIN)
    assert missing.status_code == 404 and missing.json()["error"] == "subject_not_found"


# ---- Role matrix ----------------------------------------------------------------------------

READ_PATHS = ("/api/profile", "/api/profile/history", "/api/profile/activity-goals", "/api/profile/muscle-mass")


def _write(client, kind, headers, subject=None):
    """One valid write of ``kind`` (``subject``: the ?subject= value, None for none) with the
    current expected revision of the subject the write should land on (read as local admin)."""
    query = f"?subject={subject}" if subject else ""
    target = subject or ("default" if headers in (LOCAL, ADMIN) else "alex")
    current = ok(client.get(f"/api/profile?subject={target}", headers=LOCAL))
    if kind == "entries":
        return client.post(f"/api/profile/entries{query}", headers=headers,
                           json={"kind": "height", "height_cm": 180, "effective_date": "2020-01-01",
                                 "expected_revision": current["revision"]})
    if kind == "goals":
        return client.post(f"/api/profile/activity-goals{query}", headers=headers,
                           json={"move_kcal": 300, "steps": 9000,
                                 "expected_revision": current["activity_goals"]["revision"]})
    if kind == "muscle":
        return client.post(f"/api/profile/muscle-mass{query}", headers=headers,
                           json={"day": "2024-01-01", "mass_kg": 30.5,
                                 "expected_revision": current["muscle_mass"]["revision"]})
    return client.put(f"/api/profile/timezone{query}", headers=headers, json={"home_timezone": "UTC"})


WRITE_KINDS = ("entries", "goals", "muscle", "timezone")

# identity -> (status on own/default subject, status with ?subject=default, status with ?subject=alex)
READ_MATRIX = {
    "local": (LOCAL, 200, 200, 200),
    "admin": (ADMIN, 200, 200, 200),
    "user": (USER, 200, 403, 200),
    "reader": (READER, 200, 403, 200),
    "unknown": (UNKNOWN, 403, 403, 403),
}
WRITE_MATRIX = {
    "local": (LOCAL, 200, 200, 200),
    "admin": (ADMIN, 200, 200, 200),
    "user": (USER, 200, 403, 200),
    "reader": (READER, 403, 403, 403),
    "unknown": (UNKNOWN, 403, 403, 403),
}


@pytest.mark.parametrize("who", READ_MATRIX)
@pytest.mark.parametrize("path", READ_PATHS)
def test_read_role_matrix(client, who, path):
    headers, plain, other, alex = READ_MATRIX[who]
    assert client.get(path, headers=headers).status_code == plain
    assert client.get(f"{path}?subject=default", headers=headers).status_code == other
    assert client.get(f"{path}?subject=alex", headers=headers).status_code == alex


@pytest.mark.parametrize("who", WRITE_MATRIX)
@pytest.mark.parametrize("kind", WRITE_KINDS)
def test_write_role_matrix(client, who, kind):
    headers, plain, other, alex = WRITE_MATRIX[who]
    assert _write(client, kind, headers).status_code == plain
    assert _write(client, kind, headers, "default").status_code == other
    assert _write(client, kind, headers, "alex").status_code == alex


def test_user_writes_land_on_their_subject_with_their_actor(env, client):
    response = _write(client, "goals", USER)
    revision = ok(response)["revision"]
    rows = superuser_query(env, "SELECT subject_key, recorded_by FROM profile.activity_goal_entries "
                                "WHERE revision = %s", (revision,))
    assert rows == [("alex", "google:user@example.com")]
    revision = ok(_write(client, "goals", LOCAL, "alex"))["revision"]
    assert superuser_query(env, "SELECT recorded_by FROM profile.activity_goal_entries WHERE revision = %s",
                           (revision,)) == [("local:admin",)]


def test_forbidden_write_changes_nothing(env, client):
    before = superuser_query(env, "SELECT count(*) FROM profile.activity_goal_entries")
    assert _write(client, "goals", READER).status_code == 403
    assert _write(client, "goals", USER, "default").status_code == 403
    assert superuser_query(env, "SELECT count(*) FROM profile.activity_goal_entries") == before


# ---- Writes: saved, conflict, invalid -------------------------------------------------------

def test_birth_date_conflict_and_clear(env, client):
    key = new_subject(env)
    url = f"/api/profile/entries?subject={key}"
    saved = ok(client.post(url, headers=LOCAL, json={"kind": "birth_date", "birth_date": "1980-02-29",
                                                     "expected_revision": 0}))
    assert saved["status"] == "saved"
    stale = client.post(url, headers=LOCAL, json={"kind": "birth_date", "birth_date": "1981-01-01",
                                                  "expected_revision": 0})
    assert stale.status_code == 409
    assert stale.json() == {"error": "profile_conflict",
                            "message": "The profile changed since it was read. Reload and try again.",
                            "revision": saved["revision"]}
    # Height shares the counter with the birth date: a stale height write conflicts too.
    stale = client.post(url, headers=LOCAL, json={"kind": "height", "height_cm": 170, "effective_date": "2020-01-01",
                                                  "expected_revision": 0})
    assert stale.status_code == 409
    # Other tables have their own counters.
    goals = client.post(f"/api/profile/activity-goals?subject={key}", headers=LOCAL,
                        json={"move_kcal": 500, "steps": 12000, "expected_revision": 0})
    assert goals.status_code == 200
    profile = ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))
    assert profile["birth_date"]["value"] == "1980-02-29" and profile["birth_date"]["recorded_by"] == "local:admin"
    assert profile["activity_goals"]["is_default"] is False and profile["activity_goals"]["move_kcal"] == 500

    cleared = ok(client.post(url, headers=LOCAL, json={"kind": "birth_date", "birth_date": None,
                                                       "expected_revision": profile["revision"]}))
    profile = ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))
    assert profile["revision"] == cleared["revision"]
    assert profile["birth_date"]["value"] is None and profile["birth_date"]["age_years"] is None
    assert superuser_query(env, "SELECT count(*) FROM profile.entries WHERE subject_key = %s", (key,)) == [(2,)]


@pytest.mark.parametrize("path, body", [
    ("/api/profile/entries", {"kind": "birth_date", "birth_date": "1899-12-31"}),
    ("/api/profile/entries", {"kind": "birth_date", "birth_date": "2999-01-01"}),
    ("/api/profile/entries", {"kind": "height", "height_cm": 0, "effective_date": "2020-01-01"}),
    ("/api/profile/entries", {"kind": "height", "height_cm": 500.01, "effective_date": "2020-01-01"}),
    ("/api/profile/entries", {"kind": "height", "height_cm": "170.123", "effective_date": "2020-01-01"}),
    ("/api/profile/entries", {"kind": "height", "height_cm": 170, "effective_date": "2999-01-01"}),
    ("/api/profile/activity-goals", {"move_kcal": 0, "steps": 1000}),
    ("/api/profile/activity-goals", {"move_kcal": 300, "steps": 100001}),
    ("/api/profile/muscle-mass", {"day": "2999-01-01", "mass_kg": 30}),
    ("/api/profile/muscle-mass", {"day": "2024-01-01", "mass_kg": -1}),
])
def test_invalid_values_are_400(env, client, path, body):
    key = new_subject(env)
    response = client.post(f"{path}?subject={key}", headers=LOCAL, json={**body, "expected_revision": 0})
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_profile_entry"
    for table in ("entries", "muscle_mass_entries", "activity_goal_entries"):
        assert superuser_query(env, f"SELECT count(*) FROM profile.{table} WHERE subject_key = %s", (key,)) == [(0,)]


def test_height_effective_today(env, client):
    key = new_subject(env)
    url = f"/api/profile/entries?subject={key}"
    revision = 0
    for height, effective in ((170, "2010-01-01"), (175.5, "2020-01-01"), (171, "2015-01-01"), (176, "2020-01-01")):
        revision = ok(client.post(url, headers=LOCAL, json={"kind": "height", "height_cm": height,
                                                            "effective_date": effective,
                                                            "expected_revision": revision}))["revision"]
    height = ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["height"]
    # Greatest effective date wins; for the same date the newest revision.
    assert (height["height_cm"], height["effective_date"], height["revision"]) == (176, "2020-01-01", revision)
    revision = ok(client.post(url, headers=LOCAL, json={"kind": "height", "height_cm": None,
                                                        "effective_date": "2021-06-01",
                                                        "expected_revision": revision}))["revision"]
    height = ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["height"]
    assert (height["height_cm"], height["effective_date"]) == (None, "2021-06-01")


def test_muscle_mass_latest_and_per_day(env, client):
    key = new_subject(env)
    url = f"/api/profile/muscle-mass?subject={key}"
    revision = 0
    for day, mass in (("2024-01-01", 30.5), ("2024-02-01", 31), ("2024-02-01", None)):
        revision = ok(client.post(url, headers=LOCAL, json={"day": day, "mass_kg": mass,
                                                            "expected_revision": revision}))["revision"]
    latest = ok(client.get(url, headers=LOCAL))
    assert latest["revision"] == revision and latest["entry"]["measured_day"] == "2024-01-01"
    assert latest["entry"]["mass_kg"] == 30.5
    day = ok(client.get(f"{url}&day=2024-02-01", headers=LOCAL))
    assert day["day"] == "2024-02-01" and day["entry"]["mass_kg"] is None and day["entry"]["revision"] == revision
    assert ok(client.get(f"{url}&day=2023-01-01", headers=LOCAL))["entry"] is None
    assert ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["muscle_mass"]["latest"]["mass_kg"] == 30.5
    stale = client.post(url, headers=LOCAL, json={"day": "2024-03-01", "mass_kg": 32, "expected_revision": 0})
    assert stale.status_code == 409 and stale.json()["revision"] == revision


# ---- Age ------------------------------------------------------------------------------------

def _age_for(env, client, birth: date, timezone: str = "UTC") -> int | None:
    key = new_subject(env, timezone)
    ok(client.post(f"/api/profile/entries?subject={key}", headers=LOCAL,
                   json={"kind": "birth_date", "birth_date": birth.isoformat(), "expected_revision": 0}))
    return ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["birth_date"]["age_years"]


def test_age_on_birthday_and_day_before(env, client):
    today = db_today(env)
    try:
        birthday = today.replace(year=today.year - 30)
    except ValueError:  # today is 29 February
        pytest.skip("synthetic birthday not representable on 29 February")
    assert _age_for(env, client, birthday) == 30
    assert _age_for(env, client, date.fromordinal(birthday.toordinal() + 1)) == 29


def test_age_for_29_february_birth(env, client):
    today = db_today(env)
    expected = today.year - 2000 - ((today.month, today.day) < (2, 29))
    assert _age_for(env, client, date(2000, 2, 29)) == expected


def test_age_uses_the_home_timezone(env, client):
    # Kiribati (UTC+14) and Niue (UTC-11) are more than a day apart for part of each UTC day; the
    # profile's "today" follows each subject's home zone.
    for zone in ("Pacific/Kiritimati", "Pacific/Niue"):
        key = new_subject(env, zone)
        assert ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["today"] == db_today(env, zone).isoformat()


# ---- History --------------------------------------------------------------------------------

def test_history_paging(env, client):
    key = new_subject(env)
    revisions = []
    for year in range(1980, 1985):
        revisions.append(ok(client.post(f"/api/profile/entries?subject={key}", headers=LOCAL, json={
            "kind": "birth_date", "birth_date": f"{year}-01-01",
            "expected_revision": revisions[-1] if revisions else 0}))["revision"])
    seen, cursor = [], None
    while True:
        query = f"/api/profile/history?subject={key}&limit=2" + (f"&before={cursor}" if cursor else "")
        page = ok(client.get(query, headers=LOCAL))
        assert page["table"] == "entries" and page["revision"] == revisions[-1] and len(page["items"]) <= 2
        seen.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert [item["revision"] for item in seen] == revisions[::-1]
    assert seen[0] == {"revision": revisions[-1], "kind": "birth_date", "birth_date": "1984-01-01",
                       "height_cm": None, "effective_date": None, "recorded_at": seen[0]["recorded_at"],
                       "recorded_by": "local:admin"}
    exact = ok(client.get(f"/api/profile/history?subject={key}&limit=5", headers=LOCAL))
    assert len(exact["items"]) == 5 and exact["next_cursor"] is None

    ok(client.post(f"/api/profile/activity-goals?subject={key}", headers=LOCAL,
                   json={"move_kcal": 250, "steps": 7000, "expected_revision": 0}))
    goals = ok(client.get(f"/api/profile/history?subject={key}&table=activity_goals", headers=LOCAL))
    assert [(i["move_kcal"], i["steps"]) for i in goals["items"]] == [(250, 7000)]
    assert ok(client.get(f"/api/profile/history?subject={key}&table=muscle_mass", headers=LOCAL))["items"] == []


def test_reader_sees_history_of_own_subject(client):
    page = ok(client.get("/api/profile/history?table=activity_goals", headers=READER))
    assert page["items"] and all("recorded_by" in item for item in page["items"])


# ---- Time zone ------------------------------------------------------------------------------

def test_timezone_validation(env, client):
    key = new_subject(env)
    url = f"/api/profile/timezone?subject={key}"
    for name in ("Not/AZone", "Europe/Berlinx", "utc+2"):
        response = client.put(url, headers=LOCAL, json={"home_timezone": name})
        assert response.status_code == 400 and response.json()["error"] == "invalid_timezone", name
    body = ok(client.put(url, headers=ADMIN, json={"home_timezone": "Europe/Berlin"}))
    assert body == {"subject_key": key, "display_name": "Synthetic", "is_default": False,
                    "home_timezone": "Europe/Berlin"}
    assert superuser_query(env, "SELECT home_timezone, updated_by FROM health.subjects WHERE subject_key = %s",
                           (key,)) == [("Europe/Berlin", "google:admin@example.com")]
    assert ok(client.get(f"/api/profile?subject={key}", headers=LOCAL))["home_timezone"] == "Europe/Berlin"


def test_user_sets_own_timezone(env, client):
    assert ok(client.put("/api/profile/timezone", headers=USER, json={"home_timezone": "Asia/Tokyo"}))[
        "home_timezone"] == "Asia/Tokyo"
    assert superuser_query(env, "SELECT updated_by FROM health.subjects WHERE subject_key = 'alex'") == \
        [("google:user@example.com",)]
    ok(client.put("/api/profile/timezone", headers=USER, json={"home_timezone": "UTC"}))


# ---- Schema not initialized -----------------------------------------------------------------

def test_empty_schema_reads_return_empty_shapes_and_writes_409(fresh_db):
    with TestClient(create_app(Settings.from_env(fresh_db))) as client:
        assert ok(client.get("/api/profile", headers=LOCAL))["subject"] is None
        assert ok(client.get("/api/profile/activity-goals", headers=LOCAL))["is_default"] is True
        assert ok(client.get("/api/profile/history", headers=LOCAL))["items"] == []
        assert ok(client.get("/api/profile/muscle-mass", headers=LOCAL))["entry"] is None
        response = client.post("/api/profile/activity-goals", headers=LOCAL,
                               json={"move_kcal": 300, "steps": 9000, "expected_revision": 0})
        assert response.status_code == 409 and response.json()["error"] == "schema_not_initialized"


# ---- CLI ------------------------------------------------------------------------------------

def test_cli_profile_commands(env):
    key = new_subject(env)
    sub = ("--subject", key)

    shown = cli(env, "profile", "show", *sub)
    assert shown.returncode == 0, shown.stderr
    assert "birth date:       not set" in shown.stdout and "(defaults)" in shown.stdout
    assert "revisions:        entries 0, muscle mass 0, activity goals 0" in shown.stdout

    result = cli(env, "profile", "set-birth-date", "1980-02-29", *sub)
    assert result.returncode == 0, result.stderr
    assert "using the current revision 0" in result.stdout and "saved:" in result.stdout
    # A stale expected revision is a conflict: exit 1, nothing saved, current revision named.
    result = cli(env, "profile", "set-height", "180.5", "--effective-date", "2020-01-01",
                 "--expected-revision", "0", *sub)
    assert result.returncode == 1 and "conflict" in result.stderr and "Nothing was saved" in result.stderr
    revision = superuser_query(env, "SELECT max(revision) FROM profile.entries WHERE subject_key = %s", (key,))[0][0]
    assert f"current revision is {revision}" in result.stderr
    result = cli(env, "profile", "set-height", "180.5", "--effective-date", "2020-01-01",
                 "--expected-revision", str(revision), *sub)
    assert result.returncode == 0, result.stderr
    assert cli(env, "profile", "clear-height", "--effective-date", "2021-01-01", *sub).returncode == 0
    assert cli(env, "profile", "set-goals", "--move-kcal", "400", "--steps", "8000", *sub).returncode == 0
    assert cli(env, "profile", "set-muscle-mass", "32.4", "--day", "2024-05-01", *sub).returncode == 0
    assert cli(env, "profile", "set-muscle-mass", "--clear", "--day", "2024-06-01", *sub).returncode == 0
    assert cli(env, "profile", "set-muscle-mass", "33", *sub).returncode == 0  # today
    assert cli(env, "profile", "set-timezone", "Europe/Berlin", *sub).returncode == 0

    shown = cli(env, "profile", "show", *sub).stdout
    assert "birth date:       1980-02-29, age" in shown
    assert "height:           (cleared) cm from 2021-01-01" not in shown  # no unit on a cleared value
    assert "height:           (cleared) from 2021-01-01" in shown
    assert "muscle mass:      33 kg on" in shown
    assert "activity goals:   move 400 kcal, 8000 steps\n" in shown + "\n"
    assert "home time zone:   Europe/Berlin" in shown

    history = cli(env, "profile", "history", "--limit", "2", *sub)
    assert history.returncode == 0 and "height (cleared) from 2021-01-01" in history.stdout
    assert "more: --before" in history.stdout
    before = history.stdout.strip().splitlines()[-1].split()[-1]
    older = cli(env, "profile", "history", "--before", before, *sub).stdout
    assert "birth date 1980-02-29" in older and "more:" not in older
    masses = cli(env, "profile", "history", "--table", "muscle-mass", *sub).stdout
    assert "muscle mass (cleared) on 2024-06-01" in masses and "local:" in masses

    actors = superuser_query(env, "SELECT DISTINCT recorded_by FROM profile.entries WHERE subject_key = %s", (key,))
    assert len(actors) == 1 and actors[0][0].startswith("local:")

    for args, message in (
            (("set-timezone", "Not/AZone", *sub), "unknown time zone"),
            (("set-birth-date", "1899-01-01", *sub), "invalid entry"),
            (("set-goals", "--move-kcal", "0", "--steps", "100", *sub), "invalid entry"),
            (("show", "--subject", "nobody"), "unknown subject")):
        result = cli(env, "profile", *args)
        assert result.returncode == 1 and message in result.stderr, (args, result.stderr)


def test_cli_defaults_to_the_default_subject(env):
    shown = cli(env, "profile", "show")
    assert shown.returncode == 0 and "subject:          default (default)" in shown.stdout
