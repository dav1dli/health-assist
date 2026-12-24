"""Import of stored PulsHealth batches into wellbeing data (synthetic samples only).

Unit tests cover the sample normalization, the batch reader, sessions built from sleep stages
and the hourly activity split; the database tests import batches end to end (CLI and worker),
check the derived rows, the watch-over-iPhone activity choice, replacements and deletions.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, local_headers, make_base_env,
                      make_secrets_dir, superuser)
from fastapi.testclient import TestClient

from health_assist.config import Settings
from health_assist.device_sync import activity, importer
from health_assist.wellbeing import common, sleep
from health_assist.web import create_app

WATCH = "com.aspiegel.health"
PHONE = "com.apple.health.00000000-0000-4000-8000-000000000001"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def ms(text: str) -> int:
    return int((datetime.fromisoformat(text) - EPOCH).total_seconds() * 1000)


def sample(type_: str, start: str, end: str | None = None, value=None, unit=None, source=WATCH, kind="quantity",
           category=None, sync_id=None, version=1, device=None, sample_uuid=None) -> dict:
    line = {"kind": kind, "uuid": sample_uuid or str(uuid.uuid4()), "type": type_, "start": ms(start),
            "end": ms(end or start), "sourceBundleID": source, "sourceName": "Synthetic source",
            "metadata": {}, "startContext": {"timeZoneID": "Europe/Berlin", "source": "device_current"}}
    if value is not None:
        line["value"] = value
    if unit is not None:
        line["unit"] = unit
    if category is not None:
        line["category"] = category
    if sync_id:
        line["metadata"] = {"HKMetadataKeySyncIdentifier": sync_id, "HKMetadataKeySyncVersion": version}
    if device:
        line["device"] = device
    return line


def steps(start, end, value, source=WATCH, **kw):
    return sample("HKQuantityTypeIdentifierStepCount", start, end, value, "count", source, **kw)


def batch(samples=(), deleted=()) -> bytes:
    header = {"schemaVersion": 1, "batchID": str(uuid.uuid4()), "deviceID": "synthetic", "type": "samples",
              "reason": "incremental", "exportedAt": 1.7e12, "sampleCount": len(samples),
              "deletionCount": len(deleted)}
    lines = [header, *samples, *({"deleted": {"uuid": u, "type": t}} for u, t in deleted)]
    return gzip.compress(("\n".join(json.dumps(line) for line in lines) + "\n").encode())


# ---- Normalization -----------------------------------------------------------------------------------

def test_heart_rate_sample_becomes_record_and_observation():
    line = sample("HKQuantityTypeIdentifierHeartRate", "2026-12-01T06:00:00+00:00", value=61, unit="count/min",
                  sync_id="hr-1", version=3, device={"name": "Synthetic Person's Watch", "model": "Watch"})
    record = importer.normalize(line)
    assert (record["metric"], record["unit"], record["raw_unit"], record["unit_status"], record["value_num"]) == \
        ("heart_rate.dynamic", "bpm", "count/min", "confirmed", "61")
    assert (record["native_id"], record["record_version"], record["source_code"]) == ("hr-1", 3, WATCH)
    assert record["device_code"] == "Apple Health/Watch" and "Person" not in record["device_code"]
    assert record["semantic_key"] == importer.semantic_key(line["uuid"])
    assert "value" not in record["payload"] and "uuid" not in record["payload"] and "metadata" in record["payload"]


def test_percent_fraction_and_units():
    spo2 = importer.normalize(sample("HKQuantityTypeIdentifierOxygenSaturation", "2026-12-01T06:00:00+00:00",
                                     value=0.97, unit="%"))
    assert spo2["value_num"] == "97" and spo2["flags"] == {"converted": "fraction_to_percent"}
    pounds = importer.normalize(sample("HKQuantityTypeIdentifierBodyMass", "2026-12-01T06:00:00+00:00", value=150,
                                       unit="lb"))
    assert (pounds["unit"], pounds["unit_status"]) == ("lb", "confirmed")  # excluded later as unit_not_kg
    bare = importer.normalize(sample("HKQuantityTypeIdentifierBodyMass", "2026-12-01T06:00:00+00:00", value=70.25))
    assert (bare["unit"], bare["unit_status"], bare["value_num"]) == ("kg", "unverified", "70.25")
    workout = importer.normalize(sample("HKWorkoutTypeIdentifier", "2026-12-01T06:00:00+00:00", kind="workout"))
    assert workout["metric"] is None and workout["semantic_key"] is None


def test_sleep_categories():
    core = importer.normalize(sample("HKCategoryTypeIdentifierSleepAnalysis", "2026-12-01T01:00:00+00:00",
                                     "2026-12-01T02:00:00+00:00", kind="category", category=3))
    assert (core["metric"], core["value_text"], core["unit"]) == \
        ("sleep.stage", "HKCategoryValueSleepAnalysisAsleepCore", "interval")
    bed = importer.normalize(sample("HKCategoryTypeIdentifierSleepAnalysis", "2026-12-01T01:00:00+00:00",
                                    "2026-12-01T02:00:00+00:00", kind="category", category=0))
    assert (bed["metric"], bed["value_text"]) == ("sleep.session", "recorded_sleep_session")
    assert sleep.stage_label("HKCategoryValueSleepAnalysisAsleepREM") == "dream"
    assert sleep.stage_label("HKCategoryValueSleepAnalysisAsleepUnspecified") == "unknown"


def test_read_batch_and_deletions():
    kept = steps("2026-12-01T10:00:00+00:00", "2026-12-01T10:10:00+00:00", 100)
    records, deleted = importer.read_batch(batch([kept], [(str(uuid.UUID(int=7)), "HKQuantityTypeIdentifierStepCount")]))
    assert [r["metric"] for r in records] == ["activity.steps"]
    assert deleted == [importer.semantic_key(str(uuid.UUID(int=7)))]
    with pytest.raises(Exception):
        importer.read_batch(b"not gzip")


def test_affected_ranges():
    records = [importer.normalize(steps("2026-12-01T10:00:00+00:00", "2026-12-01T10:10:00+00:00", 1)),
               importer.normalize(sample("HKQuantityTypeIdentifierHeartRate", "2026-12-02T06:00:00+00:00", value=60,
                                         unit="count/min"))]
    ranges = importer.affected(records, {"body_weight": ["2026-11-20T08:00:00+00:00", "2026-11-20T08:00:00+00:00"]})
    assert set(ranges) == {"activity", "heart_rate", "weight"}


# ---- Sleep sessions from stages -------------------------------------------------------------------------

def _stage(n, start, end, label):
    return {"id": n, "metric": "sleep.stage", "value_text": label, "start_at": datetime.fromisoformat(start),
            "end_at": datetime.fromisoformat(end), "timezone_name": None, "device_code": "Apple Health",
            "source_code": WATCH, "ingest_source": "apple_health_sync"}


def test_sessions_are_built_from_stages():
    core, deep, awake = ("HKCategoryValueSleepAnalysisAsleepCore", "HKCategoryValueSleepAnalysisAsleepDeep",
                         "HKCategoryValueSleepAnalysisAwake")
    rows = [_stage(1, "2026-12-01T22:00:00+00:00", "2026-12-01T23:00:00+00:00", core),
            _stage(2, "2026-12-01T23:00:00+00:00", "2026-12-02T01:00:00+00:00", deep),
            _stage(3, "2026-12-02T01:30:00+00:00", "2026-12-02T05:00:00+00:00", core),  # 30 min gap: same session
            _stage(4, "2026-12-02T05:00:00+00:00", "2026-12-02T05:10:00+00:00", awake),
            _stage(5, "2026-12-02T13:00:00+00:00", "2026-12-02T13:40:00+00:00", core)]  # a nap: own session
    derived = sleep.derive(rows, "UTC", date(2026, 12, 2), date(2026, 12, 2))
    (night,) = derived.rows
    assert night["session_count"] == 2 and "sessions_from_stages" in night["flags"]
    assert night["sessions"][0]["start_at"] == datetime.fromisoformat("2026-12-01T22:00:00+00:00")
    assert night["sessions"][0]["end_at"] == datetime.fromisoformat("2026-12-02T05:10:00+00:00")
    assert night["sleep_ms"] == (6 * 3600 + 30 * 60 + 40 * 60) * 1000
    assert night["boundary_variant_count"] == 0 and "offset_assumed" in night["flags"]


# ---- Activity --------------------------------------------------------------------------------------------

def _activity_row(n, start, end, value, metric="activity.steps", unit="count", source=WATCH):
    return {"metric": metric, "value_num": Decimal(value), "unit": unit, "start_at": datetime.fromisoformat(start),
            "end_at": datetime.fromisoformat(end), "device_code": "Apple Health", "source_code": source,
            "record_id": n}


def test_samples_split_at_local_hours():
    rows = [_activity_row(1, "2026-12-01T10:30:00+00:00", "2026-12-01T11:30:00+00:00", "101"),
            _activity_row(2, "2026-12-01T10:40:00+00:00", "2026-12-01T10:40:00+00:00", "5"),
            _activity_row(3, "2026-12-01T10:00:00+00:00", "2026-12-01T10:20:00+00:00", "1.2345", "activity.move", "kcal")]
    derived = activity.derive(rows, "Europe/Berlin", date(2026, 12, 1), date(2026, 12, 1))
    step_hours = sorted((h["start_at"].hour, h["value"]) for h in derived["hours"] if h["metric"] == "steps")
    assert step_hours == [(10, Decimal(55)), (11, Decimal(51))]  # 10:30-11:30 UTC = 11:30-12:30 Berlin
    (step_day,) = [d for d in derived["days"] if d["metric"] == "steps"]
    assert step_day["value"] == 106 and step_day["records"] == {1, 2}
    (move,) = [d for d in derived["days"] if d["metric"] == "move"]
    assert move["value"] == Decimal("1.2345")


def test_sources_are_separate_series():
    rows = [_activity_row(1, "2026-12-01T10:00:00+00:00", "2026-12-01T10:10:00+00:00", "100"),
            _activity_row(2, "2026-12-01T10:00:00+00:00", "2026-12-01T10:10:00+00:00", "80", source=PHONE)]
    derived = activity.derive(rows, "UTC", date(2026, 12, 1), date(2026, 12, 1))
    assert len(derived["sources"]) == 2 and sorted(d["value"] for d in derived["days"]) == [80, 100]


def test_wrong_unit_is_excluded():
    rows = [_activity_row(1, "2026-12-01T10:00:00+00:00", "2026-12-01T10:10:00+00:00", "100", unit="steps")]
    assert activity.derive(rows, "UTC", date(2026, 12, 1), date(2026, 12, 1))["excluded"] == 1


def test_flag_known():
    assert "sessions_from_stages" in common.FLAGS


# ---- Database ----------------------------------------------------------------------------------------------

db = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")
LOCAL = local_headers()


def sql(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else []


def store(env, body: bytes) -> int:
    decoded = gzip.decompress(body)
    return sql(env, """INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, line_counts,
                           type_counts, body_gzip, body_sha256, body_bytes)
                       SELECT id, subject_key, %s, 'incremental', '{}', '{}', %s, %s, %s
                         FROM device_sync.connections WHERE label = 'Synthetic phone' RETURNING id""",
               (uuid.uuid4(), body, hashlib.sha256(decoded).hexdigest(), len(decoded)))[0][0]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("dsimport") / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        sql(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        sql(environment, """INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint,
                                created_by) VALUES ('alex', 'Synthetic phone', %s, %s, 'abcd', 'test')""",
            (uuid.uuid4(), "a" * 64))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def client(env):
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as client:
        yield client


IPHONE = {"name": "Synthetic Person's iPhone", "model": "iPhone"}
DELETED_LATER = str(uuid.uuid4())


@db
def test_import_end_to_end(env, client):
    first = batch([
        # Watch steps on Dec 1 and 2; iPhone steps on Dec 1 (overlap) and Dec 3 (watch not worn).
        steps("2026-12-01T09:00:00+00:00", "2026-12-01T09:30:00+00:00", 3000, sample_uuid=DELETED_LATER),
        steps("2026-12-01T15:00:00+00:00", "2026-12-01T15:30:00+00:00", 2000),
        steps("2026-12-02T09:00:00+00:00", "2026-12-02T09:30:00+00:00", 4000),
        steps("2026-12-01T09:00:00+00:00", "2026-12-01T09:30:00+00:00", 2500, source=PHONE, device=IPHONE),
        steps("2026-12-03T09:00:00+00:00", "2026-12-03T09:30:00+00:00", 1500, source=PHONE, device=IPHONE),
        sample("HKQuantityTypeIdentifierActiveEnergyBurned", "2026-12-01T09:00:00+00:00",
               "2026-12-01T09:30:00+00:00", 120.5, "kcal"),
        # Heart rate in two sync versions of one measurement, plus one more sample.
        sample("HKQuantityTypeIdentifierHeartRate", "2026-12-01T06:00:00+00:00", value=70, unit="count/min",
               sync_id="hr-a", version=1),
        sample("HKQuantityTypeIdentifierHeartRate", "2026-12-01T06:00:00+00:00", value=72, unit="count/min",
               sync_id="hr-a", version=2),
        sample("HKQuantityTypeIdentifierHeartRate", "2026-12-01T07:00:00+00:00", value=80, unit="count/min"),
        sample("HKQuantityTypeIdentifierBodyMass", "2026-12-01T07:30:00+00:00", value=70.4, unit="kg"),
        # A night of stages only.
        sample("HKCategoryTypeIdentifierSleepAnalysis", "2026-11-30T23:00:00+00:00", "2026-12-01T01:00:00+00:00",
               kind="category", category=4),
        sample("HKCategoryTypeIdentifierSleepAnalysis", "2026-12-01T01:00:00+00:00", "2026-12-01T06:00:00+00:00",
               kind="category", category=3),
    ])
    store(env, first)
    store(env, gzip.compress(b"{broken"))
    result = cli(env, "device-sync", "import")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "batches imported 1, failed 1, records 12, observations 12" in result.stdout
    assert "superseded 1" in result.stdout and "rebuilt alex activity" in result.stdout
    progress = result.stderr  # timestamped steps; batch ids, counts and days only
    assert "device sync import: 2 batch(es) waiting" in progress and "not importable, marked failed" in progress
    assert "records 12, observations 12" in progress and "rebuilding activity 2026-" in progress
    assert "activity: 2026-" in progress and "heart_rate: finished in" in progress
    assert "Synthetic" not in progress and "72" not in progress.replace(":", " ").split()
    again = cli(env, "device-sync", "import")
    assert "batches imported 0, failed 0" in again.stdout

    hr = sql(env, "SELECT minimum, maximum, sample_count FROM wellbeing.heart_rate_days WHERE subject_key = 'alex'")
    assert [(int(a), int(b), n) for a, b, n in hr] == [(72, 80, 2)]
    night = sql(env, "SELECT sleep_ms, flags FROM wellbeing.sleep_days WHERE subject_key = 'alex' AND day = '2026-12-01'")
    assert night == [(7 * 3600 * 1000, ["offset_assumed", "sessions_from_stages"])]
    assert sql(env, "SELECT value_num FROM wellbeing.weight_days WHERE subject_key = 'alex'")[0][0] == Decimal("70.4")
    days = sql(env, """SELECT s.source_code, d.day, d.metric, d.value_num FROM wellbeing.activity_days d
                         JOIN wellbeing.activity_sources s USING (subject_key, source_key)
                        WHERE d.subject_key = 'alex' ORDER BY 1, 2, 3""")
    assert sorted((src == PHONE, str(day), metric, int(v)) for src, day, metric, v in days) == [
        (False, "2026-12-01", "move", 120), (False, "2026-12-01", "steps", 5000), (False, "2026-12-02", "steps", 4000),
        (True, "2026-12-01", "steps", 2500), (True, "2026-12-03", "steps", 1500)]

    view = client.get("/api/wellbeing/activity/series?subject=alex&start=2026-12-01&end=2026-12-04&metric=steps"
                      "&source=auto", headers=LOCAL).json()
    totals = [(b["bucket_start"][:10], int(Decimal(b["total"]))) for b in view["buckets"]]
    assert totals == [("2026-12-01", 5000), ("2026-12-02", 4000), ("2026-12-03", 1500)]  # watch wins, phone fills
    names = {s["source_code"] for s in view["sources"]}
    assert names == {WATCH, PHONE}

    # A later batch deletes a watch sample: the day is rebuilt from the remaining samples.
    store(env, batch(deleted=[(DELETED_LATER, "HKQuantityTypeIdentifierStepCount")]))
    from health_assist.jobs import Worker
    with Worker(Settings.from_env(env)) as worker:
        assert worker.acquire()
        report = worker.import_device_batches()
        assert worker.import_device_batches() is None  # nothing pending
    assert report["batches"] == 1 and report["deleted"] == 1
    watch_day = sql(env, """SELECT d.value_num FROM wellbeing.activity_days d
                              JOIN wellbeing.activity_sources s USING (subject_key, source_key)
                             WHERE d.subject_key = 'alex' AND s.source_code = %s AND d.day = '2026-12-01'
                               AND d.metric = 'steps'""", (WATCH,))
    assert watch_day == [(Decimal(2000),)]
    kept = sql(env, "SELECT count(*) FROM health.observations WHERE ingest_source = 'apple_health_sync'")[0][0]
    assert kept == 12  # nothing removed

    listed = client.get("/api/admin/device-sync", headers=LOCAL).json()["connections"][0]
    assert (listed["batches"], listed["imported"], listed["failed"]) == (3, 2, 1)
