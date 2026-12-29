"""Wellbeing slice against the throwaway database (synthetic data only).

One database per module, migrated once, seeded with invented device observations and
activity rows, then refreshed with ``health-assist stats refresh``:

| Subject | Data                                                                                   |
|---------|----------------------------------------------------------------------------------------|
| default | sleep: watch night 2024-01-10 (overlapping session, overlapping stage, nap), band      |
|         | nights 2024-01-10 (short) and 2024-01-11 (no offset); weight: tie at the latest instant |
|         | (2024-01-10), an unverified unit (2024-01-12), a pound value (excluded); BP 180/120     |
|         | and 181/80 (no offset); heart rate with duplicates and a tie, resting values; SpO2;    |
|         | activity from a watch and a phone with hours, workouts and a workout HR track          |
| alex    | (home time zone Europe/Berlin) one weight sample without an offset                    |

Profile (default): height 170 cm from 2020-01-01, 180 cm from 2024-01-11; birth date
1990-05-01. Principals: admin@example.com (admin), user@example.com / reader@example.com
(alex).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone

import psycopg
import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, local_headers,
                      make_base_env, make_secrets_dir, superuser)
from fastapi.testclient import TestClient

from health_assist.config import Settings
from health_assist.web import create_app
from health_assist.wellbeing import activity, blood_pressure, heart_rate, sleep, spo2, weight
from health_assist.wellbeing.common import METHODS, source_key

pytestmark = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOCAL = local_headers()
ADMIN = google_headers("admin@example.com")
USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")
UNKNOWN = google_headers("stranger@example.com")
HUAWEI = "huawei_health_export"
SLEEP_WATCH = source_key("sleep", ingest_source=HUAWEI, device_code="watch", source_code="app")
SLEEP_BAND = source_key("sleep", ingest_source=HUAWEI, device_code="band", source_code="app")
WEIGHT_SCALE = source_key("body_weight", ingest_source=HUAWEI, device_code="scale", source_code="app")
ACT_WATCH, ACT_PHONE = "a" * 64, "b" * 64
WORKOUT, SHORT_WORKOUT = "c" * 64, "d" * 64
HOUR = 3_600_000


def sql(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else None


def one(env, query, params=()):
    return sql(env, query, params)[0][0]


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


# Stored workout heart-rate samples as the legacy importer writes them: [epoch ms, bpm] pairs
# (workout starts 2024-01-10 09:00 UTC), plus malformed entries the read must skip and count.
WORKOUT_START_MS = 1704877200000
WORKOUT_HR_STORED = ([[WORKOUT_START_MS + i * 30000, 100 + i] for i in range(10)]
                     + [[WORKOUT_START_MS + 301500, 111], ["x", 100], [WORKOUT_START_MS, 0], [WORKOUT_START_MS, True],
                        [WORKOUT_START_MS], {"t": 0, "bpm": 100}])


class Seed:
    def __init__(self, env):
        self.env = env
        self.files: dict[str, int] = {}

    def file(self, subject: str, path: str) -> int:
        key = f"{subject}:{path}"
        if key not in self.files:
            self.files[key] = one(self.env, "INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, "
                                            "evidence_domain, ingest_source) VALUES (%s, %s, %s, 10, 'huawei', "
                                            "'wellbeing', %s) RETURNING id", (subject, path, sha(key), HUAWEI))
        return self.files[key]

    def record(self, subject: str, type_code: str = "synthetic", path: str = "huawei/part-1.json") -> int:
        file_id = self.file(subject, path)
        key = uuid.uuid4().hex
        return one(self.env, "INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, "
                             "type_code, time_precision, payload) VALUES (%s, %s, %s, %s, %s, 'millisecond', '{}') "
                             "RETURNING id", (subject, file_id, key, sha(key), type_code))

    def obs(self, subject, metric, *, value=None, text=None, unit=None, status="confirmed", start=None, end=None,
            tz="+0100", device="watch", source="app", record=None, day=None) -> int:
        record = record or self.record(subject, metric)
        obs = one(self.env, """INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, value_text,
                                   unit, raw_unit, unit_status, origin, quality_status, collection_date, timezone_name,
                                   start_at, end_at, time_precision, device_code, source_code, evidence_domain,
                                   ingest_source)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'device', 'valid', %s, %s, %s, %s, 'millisecond',
                                       %s, %s, 'wellbeing', %s) RETURNING id""",
                  (subject, sha(uuid.uuid4().hex), metric, value, text, unit, unit, status, day, tz,
                   ts(start) if start else None, ts(end) if end else None, device, source, HUAWEI))
        sql(self.env, "INSERT INTO health.observation_sources (observation_id, record_id, subject_key) VALUES (%s, %s, %s)",
            (obs, record, subject))
        return obs

    def session(self, subject, start, end, device="watch", tz="+0100"):
        return self.obs(subject, "sleep.session", text="recorded_sleep_session", unit="interval", start=start, end=end,
                        device=device, tz=tz)

    def stage(self, subject, start, end, label, device="watch", tz="+0100"):
        return self.obs(subject, "sleep.stage", text=f"PROFESSIONAL_SLEEP_{label}", unit="interval", start=start,
                        end=end, device=device, tz=tz)


def seed(env) -> dict:
    s, ids = Seed(env), {}
    d = "default"
    # Sleep: watch night with an overlapping session, a later-recorded overlapping stage and a nap.
    s.session(d, "2024-01-09T21:00:00", "2024-01-10T05:00:00")
    for start, end, label in (("2024-01-09T21:00:00", "2024-01-09T23:00:00", "SHALLOW"),
                              ("2024-01-09T23:00:00", "2024-01-10T01:00:00", "DEEP"),
                              ("2024-01-10T01:00:00", "2024-01-10T02:00:00", "DREAM"),
                              ("2024-01-10T02:00:00", "2024-01-10T02:30:00", "WAKE"),
                              ("2024-01-10T02:30:00", "2024-01-10T05:00:00", "SHALLOW"),
                              ("2024-01-10T04:00:00", "2024-01-10T04:30:00", "DEEP")):
        s.stage(d, start, end, label)
    s.session(d, "2024-01-10T03:00:00", "2024-01-10T06:00:00")
    s.stage(d, "2024-01-10T05:00:00", "2024-01-10T06:00:00", "SHALLOW")
    s.session(d, "2024-01-10T13:00:00", "2024-01-10T14:00:00")
    s.stage(d, "2024-01-10T13:00:00", "2024-01-10T14:00:00", "NOON")
    # Band: short night on 2024-01-10, a night without offset on 2024-01-11 (home time zone UTC).
    s.session(d, "2024-01-10T01:00:00", "2024-01-10T02:00:00", device="band")
    s.stage(d, "2024-01-10T01:00:00", "2024-01-10T02:00:00", "SHALLOW", device="band")
    s.session(d, "2024-01-10T22:00:00", "2024-01-11T04:00:00", device="band", tz=None)
    s.stage(d, "2024-01-10T22:00:00", "2024-01-11T04:00:00", "SHALLOW", device="band", tz=None)

    # Weight: tie at the latest instant, an unverified unit, a pound value.
    for when, value in (("2024-01-10T07:00:00", "70.0"), ("2024-01-10T18:00:00", "70.4"),
                        ("2024-01-10T18:00:00", "70.6")):
        s.obs(d, "body_weight", value=value, unit="kg", start=when, device="scale")
    s.obs(d, "body_weight", value="71.0", unit=None, status="unverified", start="2024-01-12T07:00:00", device="scale")
    s.obs(d, "body_weight", value="160", unit="lb", start="2024-01-13T07:00:00", device="scale")
    s.obs("alex", "body_weight", value="65.0", unit="kg", start="2024-07-01T22:30:00", tz=None, device="scale")

    # Blood pressure: 180/120 with a pulse (same record), 181/80 without an offset and unverified units.
    bp1 = s.record(d, "bp")
    s.obs(d, "blood_pressure.systolic", value="180", unit="mmHg", start="2024-01-10T07:00:00", device="cuff", record=bp1)
    s.obs(d, "blood_pressure.diastolic", value="120", unit="mmHg", start="2024-01-10T07:00:00", device="cuff",
          record=bp1)
    s.obs(d, "ecg.mean_heart_rate", value="70", unit="bpm", start="2024-01-10T07:00:00", device="cuff", record=bp1)
    bp2 = s.record(d, "bp")
    for metric, value in (("blood_pressure.systolic", "181"), ("blood_pressure.diastolic", "80")):
        s.obs(d, metric, value=value, unit=None, status="unverified", start="2024-01-11T07:00:00", tz=None,
              device="cuff", record=bp2)

    # Heart rate: duplicates, a tie at 10:02, resting values; SpO2 with an invalid value.
    for when, value in (("10:00", "60"), ("10:01", "62"), ("10:01", "62"), ("10:02", "70"), ("10:02", "75")):
        s.obs(d, "heart_rate.dynamic", value=value, unit="bpm", start=f"2024-01-10T{when}:00")
    for when, value in (("06:00", "55"), ("07:00", "54")):
        s.obs(d, "heart_rate.resting", value=value, unit="bpm", start=f"2024-01-10T{when}:00")
    for when, value in (("10:00", "97"), ("10:05", "95"), ("10:06", "101")):
        s.obs(d, "oxygen_saturation", value=value, unit="%", start=f"2024-01-10T{when}:00")

    # Activity: watch and phone, hours for the watch's 2024-01-10 steps, workouts, HR track, today.
    record = s.record(d, "activity", path="huawei/activity-v1/part.json")
    for key, device in ((ACT_WATCH, "watch"), (ACT_PHONE, "phone")):
        sql(env, "INSERT INTO wellbeing.activity_sources (subject_key, source_key, device_code, source_code, "
                 "method_version, unit_basis) VALUES (%s, %s, %s, 'app', 'activity-v1', 'source')", (d, key, device))
    for key, day, metric, value in ((ACT_WATCH, "2024-01-10", "steps", 8000), (ACT_PHONE, "2024-01-10", "steps", 5000),
                                    (ACT_WATCH, "2024-01-10", "move", 300), (ACT_WATCH, "2024-01-10", "exercise", 30),
                                    (ACT_PHONE, "2024-01-11", "steps", 4000)):
        sql(env, "INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num, flags) "
                 "VALUES (%s, %s, %s, %s, %s, %s, '{partial}')", (d, key, day, metric, {"exercise": "min", **activity.UNITS}[metric], value))
    sql(env, "INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num) "
             "VALUES (%s, %s, CURRENT_DATE, 'steps', 'count', 1234)", (d, ACT_WATCH))
    first = ts("2024-01-09T23:00:00")
    for hour in range(24):
        sql(env, "INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric, start_at, "
                 "end_at, utc_offset_minutes, unit, value_num, record_id, flags) VALUES (%s, %s, 'activity-hour-v1', "
                 "'2024-01-10', 'steps', %s, %s, 60, 'count', 300, %s, '{partial}')",
            (d, ACT_WATCH, first + timedelta(hours=hour), first + timedelta(hours=hour + 1), record))
    for key, minutes in ((WORKOUT, 30), (SHORT_WORKOUT, 1)):
        sql(env, "INSERT INTO wellbeing.activity_workouts (subject_key, source_key, workout_key, day, start_at, end_at, "
                 "utc_offset_minutes, activity, duration_ms, calories_kcal, steps, raw_values, record_id) VALUES "
                 "(%s, %s, %s, '2024-01-10', %s, %s, 60, 'walking', %s, 120, 3000, %s, %s)",
            (d, ACT_WATCH, key, ts("2024-01-10T09:00:00"), ts("2024-01-10T09:00:00") + timedelta(minutes=minutes),
             minutes * 60000, json.dumps({"summaryData": {"maxHeartRate": 150}}), record))
        sql(env, "INSERT INTO wellbeing.activity_workout_evidence (subject_key, source_key, workout_key, record_id) "
                 "VALUES (%s, %s, %s, %s)", (d, ACT_WATCH, key, record))
    sql(env, "INSERT INTO wellbeing.workout_heart_rate (subject_key, source_key, workout_key, method_version, record_id, "
             "source_lines, samples, excluded_count) VALUES (%s, %s, %s, 'workout-hr-v1', %s, '[]', %s, 0)",
        (d, ACT_WATCH, WORKOUT, record, json.dumps(WORKOUT_HR_STORED)))

    # Profile: heights (effective dating) and birth date.
    for kind, birth, height, effective, expected in (("height", None, 170, "2020-01-01", 0),
                                                     ("height", None, 180, "2024-01-11", 1),
                                                     ("birth_date", "1990-05-01", None, None, 2)):
        assert sql(env, "SELECT status FROM profile.add_entry('default', %s, %s, %s, %s, %s, 'local:test')",
                   (kind, birth, height, effective, expected))[0][0] == "saved"
    return ids


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    env = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("wellbeing") / "s")))
    try:
        result = cli(env, "db", "migrate")
        assert result.returncode == 0, result.stderr
        sql(env, "SELECT health.create_subject('alex', 'Alex Example', 'Europe/Berlin', 'test')")
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex"),
                                     ("reader@example.com", "reader", "alex")):
            sql(env, "SELECT access.create_principal('google', %s, %s, %s, 'test')", (email, role, subject))
        ids = seed(env)
        refresh = cli(env, "stats", "refresh")
        assert refresh.returncode == 0, refresh.stdout + refresh.stderr
        alex = cli(env, "stats", "refresh", "--subject", "alex", "--metric", "weight")
        assert alex.returncode == 0, alex.stdout + alex.stderr
        yield env, ids, refresh.stdout
    finally:
        drop_test_database(env)


@pytest.fixture(scope="module")
def env(world):
    return world[0]


@pytest.fixture(scope="module")
def client(env):
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as client:
        yield client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"] == code, response.text


def rows(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        conn.row_factory = psycopg.rows.dict_row
        return conn.execute(query, params).fetchall()


# ---- Refresh --------------------------------------------------------------------------------

def test_cli_refresh_reports_counts_and_flags(world, env):
    output = world[2]
    for name, method in METHODS.items():
        assert name in output and method in output
    assert "tie_averaged=1" in output and "overlap_resolved=" in output and "offset_assumed=" in output
    assert "unit_not_kg=1" in output
    status = cli(env, "stats", "status")
    assert status.returncode == 0 and "wellbeing.sleep_days" in status.stdout and "sleep-v7" in status.stdout
    data = json.loads(cli(env, "stats", "status", "--json").stdout)
    assert data["metrics"]["weight"]["tables"][0]["rows"] == 2
    bad = cli(env, "stats", "refresh", "--start", "2024-01-02")
    assert bad.returncode == 1 and "both start and end" in bad.stderr
    assert cli(env, "stats", "refresh", "--subject", "nobody").returncode == 1


def test_cli_refresh_reports_progress_and_lock_waits(env):
    """Progress lines go to stderr by default (names, days, counts, durations), --quiet
    silences them, and a metric lock held elsewhere is announced before the command blocks."""
    import os
    import subprocess
    import sys
    import time
    from conftest import ROOT, superuser

    ranged = cli(env, "stats", "refresh", "--metric", "weight", "--start", "2024-01-01", "--end", "2024-01-31")
    assert ranged.returncode == 0, ranged.stderr
    lines = ranged.stderr.splitlines()
    assert any("weight: refreshing 2024-01-01..2024-01-31 (31 days" in line for line in lines), ranged.stderr
    assert any("weight: finished in" in line for line in lines), ranged.stderr
    assert all(re.match(r"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d ", line) for line in lines), ranged.stderr
    assert "WRITTEN" in ranged.stdout and "WRITTEN" not in ranged.stderr
    quiet = cli(env, "stats", "refresh", "--metric", "weight", "--start", "2024-01-01", "--end", "2024-01-31",
                "--quiet")
    assert quiet.returncode == 0 and quiet.stderr == "" and "WRITTEN" in quiet.stdout
    assert cli(env, "stats", "refresh", "--metric", "weight", "--verbose", "--quiet").returncode == 0  # still accepted

    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    with superuser(env["HEALTH_DB_NAME"]) as holder:
        holder.execute("SELECT pg_advisory_lock(ops.lock_id('weight_refresh'))")
        proc = subprocess.Popen([sys.executable, "-m", "health_assist", "stats", "refresh", "--metric", "weight",
                                 "--start", "2024-01-01", "--end", "2024-01-31"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
        time.sleep(3)
        assert proc.poll() is None  # blocked on the lock
        holder.execute("SELECT pg_advisory_unlock(ops.lock_id('weight_refresh'))")
        stdout, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 0, stderr
    assert "weight: waiting for lock weight_refresh" in stderr and "weight: lock acquired after" in stderr


def test_derived_rows_follow_the_rules(env):
    night = rows(env, "SELECT * FROM wellbeing.sleep_days WHERE subject_key = 'default' AND day = '2024-01-10' "
                      "AND source_key = %s", (SLEEP_WATCH,))[0]
    assert (night["sleep_ms"], night["nap_ms"], night["session_count"], night["conflict_count"]) == \
        (int(7.5 * HOUR), HOUR, 2, 2)
    assert set(night["flags"]) == {"overlap_resolved", "inputs_discarded"} and night["method_version"] == "sleep-v7"
    # wellbeing.md §4.2: the main session's timing and coverage are stored on the night
    assert (night["main_session"], night["utc_offset_minutes"], str(night["stage_coverage"])) == (0, 60, "100.0")
    assert (night["sleep_onset_at"], night["final_wake_at"]) == (datetime(2024, 1, 9, 21, tzinfo=timezone.utc),
                                                                 datetime(2024, 1, 10, 5, tzinfo=timezone.utc))
    band = rows(env, "SELECT * FROM wellbeing.sleep_days WHERE subject_key = 'default' AND day = '2024-01-11'")[0]
    assert band["source_key"] == SLEEP_BAND and band["flags"] == ["offset_assumed"]
    assert (band["sleep_onset_at"], band["utc_offset_minutes"]) == (datetime(2024, 1, 10, 22, tzinfo=timezone.utc), 0)
    assert not rows(env, "SELECT 1 FROM wellbeing.sleep_days WHERE 'partial' = ANY(flags) OR stage_coverage IS NULL")
    assert rows(env, "SELECT offset_assumed, utc_offset_minutes FROM wellbeing.sleep_sessions WHERE day = '2024-01-11'"
                ) == [{"offset_assumed": True, "utc_offset_minutes": 0}]

    weights = {r["day"]: r for r in rows(env, "SELECT * FROM wellbeing.weight_days WHERE subject_key = 'default'")}
    assert str(weights[date(2024, 1, 10)]["value_num"]) == "70.5" and weights[date(2024, 1, 10)]["flags"] == ["tie_averaged"]
    assert weights[date(2024, 1, 12)]["unit_basis"] == "default" and date(2024, 1, 13) not in weights
    [alex] = rows(env, "SELECT * FROM wellbeing.weight_days WHERE subject_key = 'alex'")
    assert alex["day"] == date(2024, 7, 2) and alex["flags"] == ["offset_assumed"]  # Berlin summer time

    bp = {r["day"]: r for r in rows(env, "SELECT * FROM wellbeing.bp_measurements")}
    assert (bp[date(2024, 1, 10)]["pulse_value"], bp[date(2024, 1, 10)]["systolic_basis"]) == (70, "source")
    assert bp[date(2024, 1, 11)]["offset_assumed"] and bp[date(2024, 1, 11)]["diastolic_basis"] == "default"

    hr = rows(env, "SELECT * FROM wellbeing.heart_rate_days")[0]
    assert (hr["minimum"], hr["maximum"], hr["sample_count"], hr["excluded_count"], hr["flags"]) == \
        (60, 75, 3, 2, ["tie_resolved"])
    assert rows(env, "SELECT value_num FROM wellbeing.resting_heart_rate_days") == [{"value_num": 54}]
    spo = rows(env, "SELECT * FROM wellbeing.spo2_days")[0]
    assert (spo["minimum"], spo["maximum"], spo["sample_count"], spo["unit"]) == (95, 97, 2, "%")


def _derived_snapshot(env):
    snapshot = {}
    for table in ("sleep_days", "sleep_sessions", "sleep_intervals", "weight_days", "weight_samples", "bp_measurements",
                  "heart_rate_days", "resting_heart_rate_days", "spo2_days"):
        snapshot[table] = sorted(json.dumps({k: str(v) for k, v in r.items() if k != "refreshed_at"}, sort_keys=True)
                                 for r in rows(env, f"SELECT * FROM wellbeing.{table}"))
    return snapshot


def test_refresh_is_idempotent_and_replaces_old_method_rows(env):
    before = _derived_snapshot(env)
    # An old-method row inside the range (legacy method name) and one far outside the data.
    for day in ("2024-01-15", "2010-06-01"):
        sql(env, "INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code, "
                 "source_code, session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count, conflict_count, "
                 "flags) VALUES ('default', %s, %s, 'huawei-stage-session-v3', 'watch', 'app', 1, 1, 0, 0, 0, 1, 0, "
                 "'{partial}')",
            (day, SLEEP_WATCH))
    ranged = cli(env, "stats", "refresh", "--metric", "sleep", "--start", "2024-01-14", "--end", "2024-01-16")
    assert ranged.returncode == 0, ranged.stderr
    left = rows(env, "SELECT day FROM wellbeing.sleep_days WHERE method_version = 'huawei-stage-session-v3'")
    assert left == [{"day": date(2010, 6, 1)}]
    full = cli(env, "stats", "refresh", "--json")  # full history covers existing derived rows too
    assert full.returncode == 0, full.stderr
    report = json.loads(full.stdout)
    assert report["metrics"]["sleep"]["start"] <= "2010-06-01"
    assert not rows(env, "SELECT 1 FROM wellbeing.sleep_days WHERE method_version <> 'sleep-v7' "
                         "OR 'partial' = ANY(flags)")
    assert _derived_snapshot(env) == before


def test_refresh_job_runs_in_the_worker(env, client):
    for (job_id,) in sql(env, "SELECT id FROM ops.jobs WHERE state = 'queued'"):
        sql(env, "SELECT ops.cancel_job(%s, 'test', 'test cleanup')", (job_id,))
    job = ok(client.post("/api/admin/jobs", headers=LOCAL, json={
        "kind": "refresh_wellbeing", "params": {"metric": "spo2", "start": "2024-01-01", "end": "2024-01-31"},
        "reason": "synthetic refresh", "confirmed": True, "request_id": str(uuid.uuid4())}), 202)
    result = cli(env, "jobs", "run-next")
    assert result.returncode == 0 and "succeeded" in result.stdout, result.stdout + result.stderr
    detail = ok(client.get(f"/api/admin/jobs/{job['id']}", headers=LOCAL))
    report = detail["result"]["result"]
    assert report["metrics"]["spo2"]["rows_written"] == 1 and report["metrics"]["spo2"]["method"] == "spo2-v1"
    assert report["metrics"]["spo2"]["excluded"] == {"invalid_value": 1}
    bad = ok(client.post("/api/admin/jobs", headers=LOCAL, json={
        "kind": "refresh_wellbeing", "params": {"metric": "steps"}, "reason": "synthetic refresh", "confirmed": True,
        "request_id": str(uuid.uuid4())}), 400)
    assert bad["error"] == "invalid_job_request"


# ---- Role matrix ----------------------------------------------------------------------------

READ_PATHS = (
    "/api/wellbeing/sleep/series?start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/sleep/graph?day=2024-01-10",
    "/api/wellbeing/sleep/timing?start=2024-01-08&end=2024-01-12",
    "/api/wellbeing/weight/series?start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/weight/day?day=2024-01-10",
    "/api/wellbeing/body/series?measurement=body_weight&start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/body/latest",
    "/api/wellbeing/bp/series?start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/bp/day?day=2024-01-10",
    "/api/wellbeing/heart-rate/series?start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/heart-rate/day?day=2024-01-10",
    "/api/wellbeing/spo2/series?start=2024-01-01&end=2024-02-01",
    "/api/wellbeing/spo2/day?day=2024-01-10",
    "/api/wellbeing/activity/series?start=2024-01-01&end=2024-02-01&metric=steps",
    "/api/wellbeing/activity/day?day=2024-01-10",
    *(f"/api/wellbeing/{m}/view?window=month&anchor=2024-01-10"
      for m in ("sleep", "weight", "bp", "heart-rate", "spo2", "activity", "body")),
)


@pytest.mark.parametrize("headers, subject, status", [
    (LOCAL, None, 200), (ADMIN, None, 200), (ADMIN, "alex", 200), (ADMIN, "nobody", 404),
    (USER, None, 200), (USER, "alex", 200), (USER, "default", 403),
    (READER, None, 200), (READER, "default", 403), (UNKNOWN, None, 403),
])
def test_role_matrix_reads(client, headers, subject, status):
    for path in READ_PATHS:
        response = client.get(path + (f"&subject={subject}" if subject and "?" in path else
                                      f"?subject={subject}" if subject else ""), headers=headers)
        assert response.status_code == status, (path, response.text)


def test_workout_routes_scoped(client):
    query = f"source={ACT_WATCH}&workout={WORKOUT}"
    assert ok(client.get(f"/api/wellbeing/activity/workout?{query}", headers=LOCAL))["activity"] == "walking"
    error(client.get(f"/api/wellbeing/activity/workout?{query}", headers=READER), 404, "workout_not_found")  # alex
    error(client.get(f"/api/wellbeing/activity/workout?source={ACT_WATCH}&workout={SHORT_WORKOUT}", headers=LOCAL),
          404, "workout_not_found")  # hidden (< 2 minutes)
    track = ok(client.get(f"/api/wellbeing/activity/workout-heart-rate?{query}", headers=ADMIN))
    assert track["maximum_pulse"] == 150 and not track["truncated"]
    # Stored [epoch ms, bpm] pairs become {t: seconds since start_at, bpm}; malformed entries are counted.
    assert track["samples"][:3] == [{"t": 0, "bpm": 100}, {"t": 30, "bpm": 101}, {"t": 60, "bpm": 102}]
    assert len(track["samples"]) == 11 and track["samples"][-1] == {"t": 301.5, "bpm": 111}
    assert track["excluded"] == 5
    error(client.get(f"/api/wellbeing/sleep/evidence?day=2024-01-10&source={SLEEP_WATCH}&ordinal=999", headers=LOCAL),
          404, "interval_not_found")


# ---- Manual body measurements ----------------------------------------------------------------

def measure(client, headers, measurement, day, value, subject=None):
    return client.post("/api/wellbeing/body/measurements" + (f"?subject={subject}" if subject else ""),
                       headers=headers, json={"measurement": measurement, "day": day, "value": value})


def test_manual_measurement_roles_provenance_and_refresh(env, client):
    for (job_id,) in sql(env, "SELECT id FROM ops.jobs WHERE state = 'queued'"):
        sql(env, "SELECT ops.cancel_job(%s, 'test', 'test cleanup')", (job_id,))
    error(measure(client, READER, "body_weight", "2024-07-03", "64.5"), 403, "forbidden")
    error(measure(client, USER, "body_weight", "2024-07-03", "64.5", subject="default"), 403, "subject_forbidden")
    error(measure(client, UNKNOWN, "body_weight", "2024-07-03", "64.5"), 403, "no_access")
    saved = ok(measure(client, USER, "body_weight", "2024-07-03", "64.5"))
    assert (saved["status"], saved["unit"], saved["value"], saved["entered_by"]) == \
        ("saved", "kg", "64.5", "google:user@example.com")
    assert saved["refresh"]["queued"] is True
    job = rows(env, "SELECT * FROM ops.jobs WHERE id = %s", (saved["refresh"]["job_id"],))[0]
    assert (job["kind"], job["subject_key"], job["params"], job["requested_by"]) == \
        ("refresh_wellbeing", "alex", {"metric": "weight", "start": "2024-07-03", "end": "2024-07-03"},
         "google:user@example.com")
    provenance = rows(env, """SELECT o.subject_key, o.origin, o.ingest_source, o.evidence_domain, o.unit, o.value_num,
                                     sr.type_code, sr.payload, sf.kind, sf.path
                                FROM health.observations o
                                JOIN health.observation_sources os ON os.observation_id = o.id
                                JOIN health.source_records sr ON sr.id = os.record_id
                                JOIN health.source_files sf ON sf.id = sr.source_file_id
                               WHERE o.id = %s""", (saved["observation_id"],))[0]
    assert (provenance["subject_key"], provenance["origin"], provenance["ingest_source"], provenance["evidence_domain"],
            provenance["type_code"], provenance["kind"]) == ("alex", "manual", "manual_entry", "wellbeing",
                                                            "manual entry", "manual entry")
    assert provenance["payload"]["entered_by"] == "google:user@example.com" and provenance["path"].startswith("manual/")
    # Admin enters for any subject; composition entries queue nothing; invalid values are 400.
    fat = ok(measure(client, ADMIN, "body_composition.fat_percentage", "2024-01-10", "21.5", subject="alex"))
    assert fat["refresh"] is None and fat["unit"] == "%"
    ok(measure(client, LOCAL, "body_composition.fat_percentage", "2024-01-10", "22.0"))
    ok(measure(client, LOCAL, "body_composition.fat_percentage", "2024-01-10", "22.5"))  # later entry wins
    error(measure(client, USER, "body_composition.fat_percentage", "2024-07-03", "150"), 400, "invalid_measurement")
    error(measure(client, USER, "body_weight", "2024-07-03", "64.123"), 400, "invalid_measurement")
    error(client.post("/api/wellbeing/body/measurements", headers=USER,
                      json={"measurement": "body_weight", "day": "2024-07-03", "value": "64", "subject": "default"}),
          422, "invalid_request")
    # The queued refresh picks the manual entry up as its own weight series.
    result = cli(env, "jobs", "run-next", "--job-id", saved["refresh"]["job_id"])
    assert result.returncode == 0, result.stdout + result.stderr
    series_body = ok(client.get("/api/wellbeing/weight/series?start=2024-07-01&end=2024-07-08", headers=USER))
    assert len(series_body["sources"]) == 2 and series_body["selected_source"] == "auto"
    manual = next(s for s in series_body["sources"] if s["ingest_source"] == "manual_entry")
    explicit = ok(client.get(f"/api/wellbeing/weight/series?start=2024-07-01&end=2024-07-08&source={manual['source_key']}",
                             headers=USER))
    assert [(b["latest_day"], b["value_num"]) for b in explicit["buckets"]] == [("2024-07-03", "64.5")]
    latest = ok(client.get("/api/wellbeing/body/latest", headers=READER))["items"]
    assert latest["body_composition.fat_percentage"]["value"] == "21.5"
    assert latest["body_weight"]["value"] == "64.5" and latest["body_weight"]["origin"] == "manual"
    mine = ok(client.get("/api/wellbeing/body/series?measurement=body_composition.fat_percentage"
                         "&start=2024-01-01&end=2024-02-01", headers=LOCAL))
    assert [b["value_num"] for b in mine["buckets"]] == ["22.5"]


# ---- Reads ----------------------------------------------------------------------------------

def test_sleep_reads_auto_and_explicit(client):
    auto = ok(client.get("/api/wellbeing/sleep/series?start=2024-01-08&end=2024-01-15&resolution=week", headers=LOCAL))
    assert auto["selected_source"] == "auto" and auto["auto_rule"] and auto["method"] == "sleep-v7"
    assert {s["source_key"] for s in auto["sources"]} == {SLEEP_WATCH, SLEEP_BAND}
    [week] = auto["buckets"]
    assert week["mixed_sources"] is True and week["days"] == 2 and week["source_key"] in (SLEEP_WATCH, SLEEP_BAND)
    # several nights: no single onset, but the mean asleep span and the coverage
    assert week["sleep_onset_at"] is None and week["mean_asleep_span_ms"] == 7 * HOUR
    assert (week["mean_stage_coverage"], week["min_stage_coverage"], week["low_coverage_days"]) == ("100.0", "100.0", 0)
    assert "partial" not in week and set(week["flag_reasons"]) == set(week["flags"])
    daily = ok(client.get("/api/wellbeing/sleep/series?start=2024-01-08&end=2024-01-15", headers=LOCAL))
    assert [(b["bucket_start"], b["source_key"]) for b in daily["buckets"]] == [
        ("2024-01-10", SLEEP_WATCH), ("2024-01-11", SLEEP_BAND)]  # most stage time per day
    night = daily["buckets"][0]
    assert (night["sleep_onset_at"], night["sleep_onset_local"]) == ("2024-01-09T22:00:00+01:00", "22:00")
    assert (night["final_wake_at"], night["final_wake_local"]) == ("2024-01-10T06:00:00+01:00", "06:00")
    assert night["asleep_span_ms"] == 8 * HOUR and night["mean_stage_coverage"] == "100.0"
    assert night["flag_reasons"]["inputs_discarded"].startswith("inputs of this night were discarded")
    explicit = ok(client.get(f"/api/wellbeing/sleep/series?start=2024-01-08&end=2024-01-15&source={SLEEP_BAND}",
                             headers=LOCAL))
    assert explicit["selected_source"] == SLEEP_BAND and len(explicit["buckets"]) == 2
    graph = ok(client.get("/api/wellbeing/sleep/graph?day=2024-01-10", headers=LOCAL))
    assert graph["source_key"] == SLEEP_WATCH and graph["main_session"] == 0 and len(graph["sessions"]) == 2
    assert graph["summary"]["sleep_ms"] == int(7.5 * HOUR) and graph["segments"]
    summary = graph["summary"]
    assert (summary["in_bed_start_local"], summary["in_bed_end_local"]) == ("22:00", "06:00")
    assert (summary["sleep_onset_local"], summary["final_wake_local"], summary["asleep_span_ms"]) == \
        ("22:00", "06:00", 8 * HOUR)
    assert summary["in_bed_start_at"] == "2024-01-09T22:00:00+01:00" and summary["stage_coverage"] == "100.0"
    assert set(summary["flag_reasons"]) == {"overlap_resolved", "inputs_discarded"}
    timing = ok(client.get("/api/wellbeing/sleep/timing?start=2024-01-09&end=2024-01-12", headers=LOCAL))
    assert timing["source_key"] == SLEEP_WATCH and timing["items"][0]["segments"][0]["stage"] == "asleep"
    error(client.get("/api/wellbeing/sleep/timing?start=2024-01-01&end=2024-01-12", headers=LOCAL), 400, "invalid_range")
    evidence = ok(client.get(f"/api/wellbeing/sleep/evidence?day=2024-01-10&source={SLEEP_WATCH}&ordinal=0",
                             headers=LOCAL))
    assert {item["role"] for item in evidence["items"]} == {"stage", "session"}
    error(client.get("/api/wellbeing/sleep/series?start=2000-01-01&end=2024-01-01", headers=LOCAL), 400, "invalid_range")


def test_weight_day_bmi_uses_height_in_effect(client):
    before = ok(client.get("/api/wellbeing/weight/day?day=2024-01-10", headers=LOCAL))
    assert before["summary"]["value_num"] == "70.5" and before["height"]["height_cm"] == "170.00"
    assert (before["bmi"], before["bmi_category"]) == ("24.4", "Healthy weight")
    assert [s["value_num"] for s in before["samples"]] == ["70.0", "70.4", "70.6"] and before["citations"] == []
    after = ok(client.get(f"/api/wellbeing/weight/day?day=2024-01-12&source={WEIGHT_SCALE}", headers=LOCAL))
    assert after["height"]["height_cm"] == "180.00" and after["bmi"] == "21.9"
    assert after["change"] == {"previous_day": "2024-01-10", "previous_value": "70.5", "difference": "0.5",
                               "unit": "kg"}
    assert after["summary"]["unit_basis"] == "default" and len(after["citations"]) == 1
    empty = ok(client.get("/api/wellbeing/weight/day?day=2023-01-01", headers=LOCAL))
    assert empty["summary"] is None and empty["samples"] == []
    monthly = ok(client.get("/api/wellbeing/weight/series?start=2024-01-01&end=2024-03-01&resolution=month",
                            headers=LOCAL))
    assert monthly["buckets"][0]["value_num"] == "71.0" and monthly["buckets"][0]["latest_day"] == "2024-01-12"


def test_bp_reads_classify_with_one_table(client):
    body_ = ok(client.get("/api/wellbeing/bp/series?start=2024-01-01&end=2024-02-01", headers=LOCAL))
    categories = {b["latest_day"]: b["category"] for b in body_["buckets"]}
    assert categories == {"2024-01-10": "Stage 2", "2024-01-11": "Severe"}  # 180/120 is not a crisis
    assert body_["extent"] == {"minimum": "80", "maximum": "181"}
    severe = next(b for b in body_["reference"]["bands"]["systolic"] if b["category"] == "Severe")
    assert severe["lower"] == 180 and severe["lower_inclusive"] is False
    day = ok(client.get("/api/wellbeing/bp/day?day=2024-01-10", headers=LOCAL))
    assert day["count"] == 1 and day["measurements"][0]["pulse_value"] == "70"
    assert day["current"]["systolic"] == "181" and len(day["extrema"]) == 4 and day["citations"]
    error(client.get("/api/wellbeing/bp/view?window=day&anchor=2024-01-10", headers=LOCAL), 400, "window_not_supported")


def test_heart_rate_and_spo2_reads(client):
    hr = ok(client.get("/api/wellbeing/heart-rate/series?start=2024-01-01&end=2024-02-01&resolution=month",
                       headers=LOCAL))
    assert hr["buckets"][0]["minimum"] == "60" and hr["buckets"][0]["sample_mean"] == "65.7"
    assert hr["resting"]["buckets"][0]["latest"] == "54"
    day = ok(client.get("/api/wellbeing/heart-rate/day?day=2024-01-10", headers=LOCAL))
    assert [s["value_num"] for s in day["samples"]] == ["60", "62", "75"] and day["resting"]["value_num"] == "54"
    oxygen = ok(client.get("/api/wellbeing/spo2/day?day=2024-01-10", headers=LOCAL))
    assert oxygen["summary"]["sample_mean"] == "96.0" and oxygen["samples"][0]["utc_offset_minutes"] == 60
    view = ok(client.get("/api/wellbeing/spo2/view?window=day&anchor=2024-01-10", headers=LOCAL))
    assert view["extent"] == {"minimum": "95", "maximum": "97"} and view["unit"] == "%"


def test_activity_reads(client):
    steps = ok(client.get("/api/wellbeing/activity/series?start=2024-01-08&end=2024-01-15&metric=steps", headers=LOCAL))
    assert steps["selected_source"] == "auto" and steps["goal"] == 10000 and steps["goal_is_default"]
    assert [(b["bucket_start"], b["total"], b["source_key"]) for b in steps["buckets"]] == [
        ("2024-01-10", "8000", ACT_WATCH), ("2024-01-11", "4000", ACT_PHONE)]
    assert {s["device_code"] for s in steps["sources"]} == {"watch", "phone"}
    assert steps["breakdown"][0]["activity"] == "walking" and steps["breakdown"][0]["workouts"] == 1
    hours = ok(client.get("/api/wellbeing/activity/series?start=2024-01-10&end=2024-01-11&metric=steps&resolution=hour",
                          headers=LOCAL))
    assert hours["source_key"] == ACT_WATCH and len(hours["buckets"]) == 24
    assert hours["hourly_complete"] is True and hours["hourly_total"] == "7200" and hours["day_total"] == "8000"
    assert hours["buckets"][0]["local_time"] == "00:00"
    error(client.get("/api/wellbeing/activity/series?start=2024-01-10&end=2024-01-12&resolution=hour", headers=LOCAL),
          400, "invalid_range")
    day = ok(client.get("/api/wellbeing/activity/day?day=2024-01-10", headers=LOCAL))
    assert day["source_key"] == ACT_WATCH and (day["reported_workouts"], day["hidden_workouts"]) == (1, 1)
    assert {s["metric"]: s["goal"] for s in day["summaries"]} == {"move": 230, "steps": 10000}  # old exercise minutes are not read
    assert day["summaries"][0]["flags"] == ["partial"]  # informational, value still shown


def test_workout_series(client):
    week = ok(client.get("/api/wellbeing/activity/series?start=2024-01-08&end=2024-01-15&metric=workouts", headers=LOCAL))
    (bucket,) = week["buckets"]
    assert (bucket["bucket_start"], bucket["total"], bucket["workouts"]) == ("2024-01-10", "30.0", 1)  # the short one hidden
    assert week["unit"] == "min" and week["goal"] is None
    assert week["summary"] == {"workouts": 1, "duration_ms": "1800000", "observed_days": 1}
    assert [(b["activity"], b["workouts"], b["percentage"]) for b in week["breakdown"]] == [("walking", 1, "100.0")]
    day = ok(client.get("/api/wellbeing/activity/view?window=day&anchor=2024-01-10&activity_metric=workouts", headers=LOCAL))
    assert day["resolution"] == "day" and [w["activity"] for w in day["day"]["workouts"]] == ["walking"]
    for window in ("week", "month", "year", "10y"):
        view = ok(client.get(f"/api/wellbeing/activity/view?window={window}&anchor=2024-01-10&activity_metric=workouts",
                             headers=LOCAL))
        assert view["series"]["summary"]["workouts"] == 1 and view["extent"] == {"minimum": "30.0", "maximum": "30.0"}
    error(client.get("/api/wellbeing/activity/series?start=2024-01-10&end=2024-01-11&metric=workouts&resolution=hour",
                     headers=LOCAL), 400, "invalid_range")
    assert client.get("/api/wellbeing/activity/series?start=2024-01-08&end=2024-01-15&metric=exercise",
                      headers=LOCAL).status_code == 422


def test_views_return_one_chart(client):
    for metric, window in (("sleep", "day"), ("sleep", "week"), ("sleep", "month"), ("sleep", "3y"), ("weight", "day"),
                           ("weight", "10y"), ("bp", "year"), ("heart-rate", "day"), ("heart-rate", "year"),
                           ("activity", "day"), ("activity", "year"), ("body", "day")):
        view = ok(client.get(f"/api/wellbeing/{metric}/view?window={window}&anchor=2024-01-10", headers=LOCAL))
        assert view["metric"] == metric and view["window"] == window and "extent" in view
    sleep_day = ok(client.get("/api/wellbeing/sleep/view?window=day&anchor=2024-01-10", headers=LOCAL))
    assert sleep_day["day"]["main_session"] == 0 and sleep_day["timing"]["items"]
    sleep_month = ok(client.get("/api/wellbeing/sleep/view?window=month&anchor=2024-01-10", headers=LOCAL))
    assert sleep_month["comparison"]["start"] == "2023-12-01" and sleep_month["resolution"] == "day"
    weight_day = ok(client.get("/api/wellbeing/weight/view?window=day&anchor=2024-01-10", headers=LOCAL))
    assert weight_day["resolution"] == "month" and weight_day["day"]["bmi"] == "24.4"
    assert weight_day["series"]["start"] == "2014-01-11"
    act = ok(client.get("/api/wellbeing/activity/view?window=day&anchor=2024-01-10&activity_metric=steps",
                        headers=LOCAL))
    assert act["resolution"] == "hour" and act["series"]["hourly_complete"] and act["goals"]["steps"] == 10000
    hr_year = ok(client.get("/api/wellbeing/heart-rate/view?window=year&anchor=2024-01-10", headers=LOCAL))
    assert hr_year["resolution"] == "month" and hr_year["extent"] == {"minimum": "60", "maximum": "75"}


def test_overview_wellbeing(client, env):
    body_ = ok(client.get("/api/overview", headers=LOCAL))["wellbeing"]
    assert body_["available"] is True
    assert (body_["weight"]["value"], body_["weight"]["date"], body_["weight"]["bmi"]) == ("71.0", "2024-01-12", "21.9")
    assert body_["blood_pressure"]["category"] == "Severe" and body_["blood_pressure"]["date"] == "2024-01-11"
    assert body_["sleep"]["date"] == "2024-01-11" and body_["sleep"]["source_key"] == SLEEP_BAND
    assert (body_["sleep"]["sleep_onset_at"], body_["sleep"]["sleep_onset_local"], body_["sleep"]["final_wake_local"]) \
        == ("2024-01-10T22:00:00+00:00", "22:00", "04:00")
    assert body_["sleep"]["asleep_span_ms"] == 6 * HOUR and body_["sleep"]["stage_coverage"] == "100.0"
    assert set(body_["sleep"]["flag_reasons"]) == {"offset_assumed"}
    assert body_["resting_heart_rate"]["value"] == "54" and body_["spo2"]["value"] == "95"
    today = body_["activity"]["today"]
    assert today["steps"] == {"value": "1234", "unit": "count", "goal": 10000} and today["source_key"] == ACT_WATCH
    assert body_["activity"]["yesterday"]["steps"]["value"] is None
    assert all(body_[key]["domain"] == "wellbeing" for key in ("weight", "blood_pressure", "sleep", "spo2"))
    sql(env, "SELECT health.create_subject('blank', 'Blank', 'UTC', 'test')")
    empty = ok(client.get("/api/overview?subject=blank", headers=ADMIN))["wellbeing"]
    assert empty["available"] is False and set(empty) == set(body_)
    assert empty["weight"] is None and empty["activity"]["today"]["steps"]["value"] is None


# ---- Performance: series queries use indexes ----------------------------------------------------

SUBJECTS, SOURCES, DAYS = 20, 3, 3650


def _fill(conn):
    """~219k synthetic rows per derived table (20 subjects × 3 sources × 10 years; hours:
    20 subjects × 1 source × 365 days × 24). Triggers and FK checks are skipped
    (session_replication_role = replica); CHECK constraints still apply."""
    conn.execute("SET session_replication_role = replica")
    conn.execute("""INSERT INTO health.subjects (subject_key, display_name, created_by, updated_by)
                    SELECT 's' || lpad(n::text, 2, '0'), 'Synthetic', 'test', 'test' FROM generate_series(0, %s) n""",
                 (SUBJECTS - 1,))
    base = f"""FROM generate_series(0, {SUBJECTS - 1}) s, generate_series(0, {SOURCES - 1}) k,
                    generate_series(0, {DAYS - 1}) d"""
    subject = "'s' || lpad(s::text, 2, '0')"
    key = "encode(sha256(convert_to('src' || k, 'UTF8')), 'hex')"
    day = "DATE '2015-01-01' + d"
    conn.execute(f"""INSERT INTO wellbeing.sleep_days (subject_key, day, source_key, method_version, device_code,
                         source_code, sleep_ms, session_ms, covered_ms, awake_ms, nap_ms, unknown_ms, session_count,
                         conflict_count, awakening_count)
                     SELECT {subject}, {day}, {key}, 'sleep-v5', 'dev' || k, 'app', 25000000, 28000000, 27000000,
                            1000000, 0, 0, 1, 0, 1 {base}""")
    conn.execute(f"""INSERT INTO wellbeing.weight_days (subject_key, day, source_key, method_version, device_code,
                         source_code, ingest_source, unit_basis, value_num, sample_count, flags)
                     SELECT {subject}, {day}, {key}, 'weight-v5', 'dev' || k, 'app', 'huawei_health_export', 'source',
                            70 + (d % 10), 1, '{{tie_averaged}}' {base}""")
    for table in ("heart_rate_days", "spo2_days"):
        ingest = (", ingest_source", ", 'huawei_health_export'") if table == "spo2_days" else ("", "")
        conn.execute(f"""INSERT INTO wellbeing.{table} (subject_key, day, source_key, method_version, device_code,
                             source_code, unit_basis, minimum, maximum, value_sum, sample_count, excluded_count{ingest[0]})
                         SELECT {subject}, {day}, {key}, 'v', 'dev' || k, 'app', 'source', 50, 90, 7000, 100, 0
                                {ingest[1]} {base}""")
    conn.execute(f"""INSERT INTO wellbeing.bp_measurements (subject_key, day, source_key, method_version, pair_key,
                         measured_at, utc_offset_minutes, device_code, source_code, ingest_source, source_type,
                         systolic, diastolic, systolic_id, diastolic_id, systolic_basis, diastolic_basis,
                         systolic_origin, diastolic_origin)
                     SELECT {subject}, {day}, {key}, 'bp-v2', encode(sha256(convert_to(s || '-' || k || '-' || d, 'UTF8')),
                            'hex'), ({day})::timestamptz + interval '8 hours', 0, 'dev' || k, 'app',
                            'huawei_health_export', 'bp', 120 + (d % 20), 80, 1, 2, 'source', 'source', 'device',
                            'device' {base}""")
    conn.execute(f"""INSERT INTO wellbeing.activity_sources (subject_key, source_key, device_code, source_code,
                         method_version, unit_basis)
                     SELECT {subject}, {key}, 'dev' || k, 'app', 'activity-v1', 'source'
                       FROM generate_series(0, {SUBJECTS - 1}) s, generate_series(0, {SOURCES - 1}) k""")
    conn.execute(f"""INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num)
                     SELECT {subject}, {key}, {day}, 'steps', 'count', 5000 + d % 3000 {base}""")
    conn.execute(f"""INSERT INTO wellbeing.activity_hours (subject_key, source_key, method_version, day, metric,
                         start_at, end_at, utc_offset_minutes, unit, value_num, record_id)
                     SELECT {subject}, encode(sha256(convert_to('src0', 'UTF8')), 'hex'), 'h', DATE '2024-01-01' + d,
                            'steps', (DATE '2024-01-01' + d)::timestamp AT TIME ZONE 'UTC' + h * interval '1 hour',
                            (DATE '2024-01-01' + d)::timestamp AT TIME ZONE 'UTC' + (h + 1) * interval '1 hour',
                            0, 'count', 100, 1
                       FROM generate_series(0, {SUBJECTS - 1}) s, generate_series(0, 364) d, generate_series(0, 23) h""")
    conn.execute("SET session_replication_role = origin")
    for table in ("sleep_days", "weight_days", "heart_rate_days", "spo2_days", "bp_measurements", "activity_days",
                  "activity_hours", "activity_sources"):
        conn.execute(f"ANALYZE wellbeing.{table}")


def test_samples_function_returns_the_observations_of_a_range(env):
    """wellbeing.samples() equals the plain query it replaces, for instants and day-precision rows."""
    metrics = [r["metric"] for r in rows(env, "SELECT DISTINCT metric FROM health.observations "
                                              "WHERE evidence_domain = 'wellbeing' AND subject_key = 'default'")]
    assert len(metrics) > 5
    for low, high in ((date(2024, 1, 10), date(2024, 1, 11)), (date(2024, 1, 1), date(2025, 1, 1))):
        params = {"metrics": metrics, "low": low, "high": high}
        expected = rows(env, """SELECT * FROM health.observations o
                                 WHERE subject_key = 'default' AND evidence_domain = 'wellbeing'
                                   AND ((start_at >= %(low)s::timestamp AT TIME ZONE 'UTC'
                                         AND start_at < %(high)s::timestamp AT TIME ZONE 'UTC')
                                        OR (start_at IS NULL AND collection_date >= %(low)s AND collection_date < %(high)s))
                                 ORDER BY id""", params)
        found = rows(env, """SELECT * FROM wellbeing.samples('default', %(metrics)s::text[],
                                 %(low)s::timestamp AT TIME ZONE 'UTC', %(high)s::timestamp AT TIME ZONE 'UTC')
                              ORDER BY id""", params)
        assert expected and found == expected
    everything = one(env, "SELECT count(*) FROM wellbeing.samples('default', NULL, '-infinity', 'infinity')")
    assert everything == one(env, "SELECT count(*) FROM health.observations WHERE subject_key = 'default' "
                                  "AND evidence_domain = 'wellbeing'")


def test_samples_function_is_inlined_and_uses_an_index(fresh_db):
    assert cli(fresh_db, "db", "migrate").returncode == 0
    with superuser(fresh_db["HEALTH_DB_NAME"]) as conn:
        conn.execute("""INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, unit, unit_status,
                            origin, quality_status, start_at, end_at, time_precision, evidence_domain, ingest_source)
                        SELECT 'default', encode(sha256(convert_to(n::text, 'UTF8')), 'hex'), 'heart_rate.dynamic', 60,
                               'bpm', 'confirmed', 'device', 'valid', t, t, 'second', 'wellbeing', 'apple_health_sync'
                          FROM generate_series(1, 50000) n,
                               LATERAL (SELECT timestamptz '2024-01-01 00:00+00' + n * interval '4 minutes' AS t) s""")
        conn.execute("ANALYZE health.observations")
        cursor = psycopg.ClientCursor(conn)
        for query in (
                """SELECT count(*) FROM wellbeing.samples('default', ARRAY['heart_rate.dynamic'],
                       '2024-02-01+00', '2024-02-02+00') o WHERE o.is_preferred""",
                # As for a workout's pulse: the bounds come from another row.
                """SELECT count(*) FROM (SELECT timestamptz '2024-02-01 08:00+00' + n * interval '1 day' AS at
                                           FROM generate_series(1, 3) n) w
                     JOIN LATERAL wellbeing.samples('default', ARRAY['heart_rate.dynamic'], w.at,
                              w.at + interval '1 hour') o ON o.is_preferred"""):
            cursor.execute("EXPLAIN (FORMAT JSON) " + query)
            plan = cursor.fetchone()[0][0]["Plan"]
            text = json.dumps(plan)
            assert '"Function Name": "samples"' not in text and "Index Cond" in text, text[:2000]
            assert not _seq_scans(plan, "observations"), text[:2000]


def _seq_scans(plan, table: str) -> list[str]:
    found = []
    if plan.get("Node Type") == "Seq Scan" and plan.get("Relation Name") == table:
        found.append(table)
    for child in plan.get("Plans", []):
        found.extend(_seq_scans(child, table))
    return found


def test_series_queries_use_indexes(fresh_db):
    assert cli(fresh_db, "db", "migrate").returncode == 0
    with superuser(fresh_db["HEALTH_DB_NAME"]) as conn:
        _fill(conn)
        source = one(fresh_db, "SELECT encode(sha256(convert_to('src1', 'UTF8')), 'hex')")
        cases = []
        tables = (sleep.SERIES, weight.SERIES, blood_pressure.SERIES, heart_rate.SERIES, spo2.SERIES, activity.SERIES)
        for table in tables:
            extra = {"metric": "steps"} if table is activity.SERIES else {}
            for (start, end), resolution in (((date(2024, 1, 1), date(2025, 1, 1)), "day"),
                                             ((date(2022, 1, 1), date(2025, 1, 1)), "week"),
                                             ((date(2015, 1, 1), date(2025, 1, 1)), "month")):
                params = {"subject": "s07", "start": start, "end": end, "source": source, **extra}
                for auto in (False, True):
                    cases.append((table.table, table.series_sql(resolution, auto), params))
                cases.append((table.table, table.sources_sql(), params))
        hour_sql = """SELECT h.start_at FROM wellbeing.activity_hours h WHERE h.subject_key = %(subject)s
                        AND h.source_key = %(source)s AND h.day = %(day)s AND h.metric = %(metric)s
                      ORDER BY h.start_at LIMIT 27"""
        cases.append(("activity_hours", hour_sql, {"subject": "s07", "source": one(
            fresh_db, "SELECT encode(sha256(convert_to('src0', 'UTF8')), 'hex')"), "day": date(2024, 6, 1),
            "metric": "steps"}))
        cursor = psycopg.ClientCursor(conn)
        assert one(fresh_db, "SELECT count(*) FROM wellbeing.sleep_days") >= 200_000
        for table, query, params in cases:
            cursor.execute("EXPLAIN (FORMAT JSON) " + query, params)
            plan = cursor.fetchone()[0][0]["Plan"]
            name = table.split(".")[-1]
            assert not _seq_scans(plan, name), (table, query, json.dumps(plan)[:2000])


def test_sleep_timing_covers_every_night_when_stage_intervals_exceed_the_cap(env, client):
    """Regression: the timing view capped raw stage intervals, so with real devices (~450
    intervals per night) only the first nights of a week got segments. Intervals are now
    merged per session in SQL before the cap applies."""
    from health_assist.wellbeing import sleep as sleep_module
    s = Seed(env)
    existing = rows(env, "SELECT id FROM health.source_files WHERE subject_key = 'alex' AND path = 'huawei/part-1.json'")
    if existing:  # the module fixture already created this subject's source file
        s.files["alex:huawei/part-1.json"] = existing[0][0] if isinstance(existing[0], (tuple, list)) else existing[0]["id"]
    nights = 7
    per_night = 200
    assert nights * per_night > sleep_module.TIMING_INTERVALS_MAX
    for night in range(nights):
        day = datetime(2025, 3, 3) + timedelta(days=night)
        start = day.replace(hour=22)
        s.obs("alex", "sleep.session", text="recorded_sleep_session", unit="interval",
              start=start.isoformat(), end=(start + timedelta(minutes=per_night)).isoformat(), device="band")
        for minute in range(per_night):
            label = "SHALLOW" if minute % 2 == 0 else "DEEP"
            a = start + timedelta(minutes=minute)
            s.obs("alex", "sleep.stage", text=f"PROFESSIONAL_SLEEP_{label}", unit="interval",
                  start=a.isoformat(), end=(a + timedelta(minutes=1)).isoformat(), device="band")
    refresh = cli(env, "stats", "refresh", "--subject", "alex", "--metric", "sleep")
    assert refresh.returncode == 0, refresh.stdout + refresh.stderr
    timing = ok(client.get("/api/wellbeing/sleep/timing?subject=alex&start=2025-03-04&end=2025-03-11", headers=LOCAL))
    assert timing["truncated"] is False
    assert len(timing["items"]) == nights
    for item in timing["items"]:
        # alternating light/deep minutes are all "asleep": one merged segment per night
        assert [segment["stage"] for segment in item["segments"]] == ["asleep"]
