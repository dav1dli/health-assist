"""Synced workouts (migration 019; synthetic samples only): import, corrections, deletions, pulse
from the ordinary heart-rate samples, one source per day, and the upgrade."""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from conftest import (ROOT, cli, create_test_database, drop_test_database, local_headers, make_base_env,
                      make_secrets_dir)
from test_device_sync_import import WATCH, batch, client, db as needs_db, env, sample, sql, store  # noqa: F401

from health_assist.device_sync import activity, importer

LOCAL = local_headers()
OTHER_APP = "com.example.tracker"
SCHEMA = ROOT / "src" / "db" / "schema"


def workout(start: str, minutes: float, type_: str = "cycling", *, source=WATCH, sync_id=None, **detail) -> dict:
    begin = datetime.fromisoformat(start)
    line = sample(importer.WORKOUT_TYPE, start, (begin + timedelta(minutes=minutes)).isoformat(), source=source,
                  kind="workout", sync_id=sync_id, sample_uuid=detail.pop("sample_uuid", None))
    line["workout"] = {"activityType": type_, "duration": minutes * 60, "statistics": {}, **detail}
    return line


def pulse(at: str, value: int) -> dict:
    return sample("HKQuantityTypeIdentifierHeartRate", at, value=value, unit="count/min")


def run_import(env) -> None:
    result = cli(env, "device-sync", "import")
    assert result.returncode == 0, result.stdout + result.stderr


def view(client, window: str, anchor: str) -> dict:
    response = client.get(f"/api/wellbeing/activity/view?subject=alex&window={window}&anchor={anchor}"
                          "&activity_metric=workouts", headers=LOCAL)
    assert response.status_code == 200, response.text
    return response.json()


# ---- Pure rules -------------------------------------------------------------------------------------------

def _row(**changes) -> dict:
    return {"id": 1, "value_text": "running", "start_at": datetime(2026, 7, 1, 22, 30, tzinfo=timezone.utc),
            "end_at": datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc), "device_code": "Apple Health",
            "source_code": WATCH, "record_id": 9, "record_key": "UUID-1", "native_id": "w-1",
            "workout": {"activityType": "running", "duration": 3000.5}, **changes}


def _derive(**changes) -> list[dict]:
    return activity.derive_workouts([_row(**changes)], "Europe/Berlin", date(2026, 7, 1), date(2026, 7, 31))


def test_workout_belongs_to_the_local_day_it_starts():
    (row,) = _derive()
    assert (row["day"], row["offset"], row["duration_ms"]) == (date(2026, 7, 2), 120, 3000500)
    assert row["calories"] is None and row["distance"] is None and row["pulse"] is None


def test_workout_key_survives_a_rewrite_by_the_app():
    assert _derive()[0]["workout_key"] == _derive(record_key="UUID-2", record_id=10)[0]["workout_key"]
    assert _derive()[0]["workout_key"] != _derive(native_id="w-2")[0]["workout_key"]


@pytest.mark.parametrize("name, stored", [("strength_training", "strength_training"), ("Odd Name", "other"), ("", "other")])
def test_workout_type_names(name, stored):
    assert _derive(value_text=name)[0]["activity"] == stored


def test_unusable_numbers_are_left_out():
    (row,) = _derive(workout={"duration": -1, "totalEnergyKcal": "many", "totalDistanceMeters": float("inf"),
                              "statisticsDetail": {"HKQuantityTypeIdentifierHeartRate": {"avg": 0}}})
    assert row["duration_ms"] is row["calories"] is row["distance"] is row["pulse"] is None


def test_long_event_lists_are_not_copied():
    (row,) = _derive(workout={"duration": 60, "events": [{"type": "lap"}] * 5, "activities": [{}], "statistics": {}})
    assert set(row["raw"]) == {"duration", "statistics"}


# ---- Database ---------------------------------------------------------------------------------------------

@needs_db
def test_workout_from_sync_to_page(env, client):
    ride = workout("2026-03-02T09:00:00+00:00", 40, totalEnergyKcal=310.25, totalDistanceMeters=12345.6, sync_id="ride")
    store(env, batch([ride, workout("2026-03-02T18:00:00+00:00", 20, "rowing", sync_id="row", totalEnergyKcal=150),
                      workout("2026-03-05T18:00:00+00:00", 1, "walking", sync_id="short"),
                      pulse("2026-03-02T08:59:00+00:00", 60), pulse("2026-03-02T09:10:00+00:00", 120),
                      pulse("2026-03-02T09:30:00+00:00", 131), pulse("2026-03-02T09:41:00+00:00", 70)]))
    run_import(env)
    day = view(client, "day", "2026-03-02")["day"]
    found = {w["activity"]: w for w in day["workouts"]}
    assert set(found) == {"cycling", "rowing"}
    assert (found["cycling"]["duration_ms"], Decimal(found["cycling"]["calories_kcal"]),
            Decimal(found["cycling"]["distance_m"])) == (2400000, Decimal("310.25"), Decimal("12345.6"))
    assert (found["cycling"]["average_pulse"], found["cycling"]["pulse_basis"]) == ("126", "heart_rate_samples")
    assert found["rowing"]["average_pulse"] is None and found["rowing"]["distance_m"] is None

    track = client.get("/api/wellbeing/activity/workout-heart-rate?subject=alex", headers=LOCAL, params={
        "subject": "alex", "source": day["source_key"], "workout": found["cycling"]["workout_key"]}).json()
    assert track["samples"] == [{"t": 600.0, "bpm": 120.0}, {"t": 1800.0, "bpm": 131.0}]  # only during the workout
    assert (track["maximum_pulse"], track["pulse_basis"]) == (131, "heart_rate_samples")

    month = view(client, "month", "2026-03-02")["series"]
    assert [(b["bucket_start"], b["total"], b["workouts"]) for b in month["buckets"]] == [("2026-03-02", "60.0", 2)]
    assert [(b["activity"], b["percentage"]) for b in month["breakdown"]] == [("cycling", "66.7"), ("rowing", "33.3")]

    # The app rewrites the ride (new UUID, longer) and deletes the old sample; then the rowing goes.
    store(env, batch([workout("2026-03-02T09:00:00+00:00", 50, sync_id="ride")],
                     deleted=[(ride["uuid"], importer.WORKOUT_TYPE)]))
    run_import(env)
    day = view(client, "day", "2026-03-02")["day"]
    rewritten = next(w for w in day["workouts"] if w["activity"] == "cycling")
    assert rewritten["duration_ms"] == 3000000 and rewritten["workout_key"] == found["cycling"]["workout_key"]
    assert len(day["workouts"]) == 2


@needs_db
def test_deleted_workout_disappears(env, client):
    gone = str(uuid.uuid4())
    store(env, batch([workout("2026-04-02T09:00:00+00:00", 30, sample_uuid=gone)]))
    run_import(env)
    assert len(view(client, "day", "2026-04-02")["day"]["workouts"]) == 1
    store(env, batch(deleted=[(gone, importer.WORKOUT_TYPE)]))
    run_import(env)
    assert view(client, "day", "2026-04-02")["day"]["workouts"] == []


@needs_db
def test_a_workout_recorded_by_two_apps_counts_once(env, client):
    store(env, batch([workout("2026-05-02T09:00:00+00:00", 30), workout("2026-05-02T18:00:00+00:00", 20),
                      workout("2026-05-02T09:01:00+00:00", 29, source=OTHER_APP),
                      workout("2026-05-03T09:00:00+00:00", 15, "yoga", source=OTHER_APP)]))
    run_import(env)
    series = view(client, "month", "2026-05-02")["series"]
    assert len(series["sources"]) == 2 and series["selected_source"] == "auto"
    assert [(b["bucket_start"], b["workouts"]) for b in series["buckets"]] == [("2026-05-02", 2), ("2026-05-03", 1)]
    assert {b["activity"]: b["workouts"] for b in series["breakdown"]} == {"cycling": 2, "yoga": 1}
    assert series["summary"]["workouts"] == 3


@needs_db
def test_upgrade_picks_up_workouts_synced_before(tmp_path):
    old_schema = tmp_path / "schema"
    old_schema.mkdir()
    for path in sorted(SCHEMA.glob("*.sql")):
        if path.name < "019":
            shutil.copy(path, old_schema)
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path / "s")))
    try:
        assert cli({**environment, "HEALTH_SCHEMA_DIR": str(old_schema)}, "db", "migrate").returncode == 0
        sql(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        sql(environment, """INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint,
                                created_by) VALUES ('alex', 'Synthetic phone', %s, %s, 'abcd', 'test')""",
            (uuid.uuid4(), "b" * 64))
        repeated = workout("2026-06-01T09:00:00+00:00", 30, sync_id="a")
        for lines in ([repeated, workout("2026-06-02T09:00:00+00:00", 20, "hiking", sync_id="b")], [repeated],
                      [workout("2026-06-01T09:00:00+00:00", 45, sync_id="a")]):
            body = batch(lines)
            records, _ = importer.read_batch(body)
            for record in records:  # as the importer of 018 wrote them: a record without an observation
                for field in ("semantic_key", "metric", "value_text", "value_num", "unit", "raw_unit", "unit_status", "flags"):
                    record.pop(field, None)
            sql(environment, "SELECT device_sync.import_batch(%s, %s, '[]', 'test')",
                (store(environment, body), json.dumps(records)))
        assert sql(environment, "SELECT count(*) FROM health.observations") == [(0,)]

        assert cli(environment, "db", "migrate").returncode == 0
        run_import(environment)
        assert sql(environment, "SELECT activity, day::text, duration_ms FROM wellbeing.activity_workouts ORDER BY day") == [
            ("cycling", "2026-06-01", 2700000), ("hiking", "2026-06-02", 1200000)]
        assert sql(environment, "SELECT count(*), count(*) FILTER (WHERE is_preferred) FROM health.observations") == [(3, 2)]
        # The importer recognises a sample stored before the upgrade.
        store(environment, batch([repeated]))
        run_import(environment)
        assert sql(environment, "SELECT count(*) FROM health.observations") == [(3,)]
    finally:
        drop_test_database(environment)
