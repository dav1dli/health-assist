"""Reliability of the device sync import (migration 016; synthetic samples only): interrupted
rebuilds are continued, one bad batch never blocks the others, only affected days are rebuilt,
a statement timeout is not an outage, and the upgrade repairs days lost before it."""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import date, timedelta
from decimal import Decimal

import psycopg
import pytest
from conftest import (ROOT, cli, create_test_database, drop_test_database, make_base_env, make_secrets_dir)
from test_device_sync_import import batch, db as needs_db, env, sample, sql, steps, store  # noqa: F401 - env is a fixture

from health_assist import db, jobs
from health_assist.config import Settings
from health_assist.device_sync import importer
from health_assist.web.errors import error_for_exception
from health_assist.wellbeing import refresh as wellbeing_refresh

HEART_RATE = "HKQuantityTypeIdentifierHeartRate"
SCHEMA = ROOT / "src" / "db" / "schema"


def heart_rate(at: str, value=70, **kw) -> dict:
    return sample(HEART_RATE, at, value=value, unit="count/min", **kw)


def marks(env) -> list[tuple[str, str]]:
    return [(target, str(day)) for target, day in
            sql(env, "SELECT target, day FROM device_sync.rebuild_days ORDER BY target, day")]


def hr_days(env, first: str, last: str) -> list[str]:
    return [str(row[0]) for row in sql(
        env, "SELECT DISTINCT day FROM wellbeing.heart_rate_days WHERE subject_key = 'alex' AND day BETWEEN %s AND %s "
             "ORDER BY day", (first, last))]


def step_total(env, day: str):
    return sql(env, "SELECT sum(value_num) FROM wellbeing.activity_days WHERE subject_key = 'alex' AND day = %s "
                    "AND metric = 'steps'", (day,))[0][0]


# ---- Pure rules ------------------------------------------------------------------------------------------

def test_day_ranges_never_span_distant_days():
    day = date(2026, 12, 1)
    assert importer.day_ranges([day, day + timedelta(days=1), day + timedelta(days=5), date(2012, 1, 1)]) == [
        (date(2012, 1, 1), date(2012, 1, 1)), (day, day + timedelta(days=5))]
    assert importer.day_ranges([]) == []
    ranges = importer.day_ranges([day + timedelta(days=n) for n in range(4000)])
    assert all((end - start).days < importer.MAX_RANGE_DAYS for start, end in ranges)
    assert sum((end - start).days + 1 for start, end in ranges) == 4000


def test_characters_the_database_cannot_store_are_replaced():
    line = heart_rate("2026-12-01T06:00:00+00:00")
    line["metadata"] = {"no\x00te": ["a\x00b", "\ud800"], "HKMetadataKeySyncIdentifier": "id\x001"}
    record = importer.normalize(line)
    assert record["payload"]["metadata"]["no�te"] == ["a�b", "�"]
    assert record["native_id"] == "id�1"
    assert importer.normalize(heart_rate("2026-12-01T06:00:00+00:00", sample_uuid=line["uuid"]))["payload"]["metadata"] == {}


def test_a_statement_error_is_not_an_outage():
    for error in (psycopg.errors.QueryCanceled, psycopg.errors.DeadlockDetected, psycopg.errors.LockNotAvailable,
                  psycopg.errors.SerializationFailure, psycopg.errors.ProgramLimitExceeded):
        assert issubclass(error, psycopg.OperationalError) and not db.is_unavailable_error(error("synthetic"))
    for error in (psycopg.OperationalError("lost"), psycopg.errors.AdminShutdown("x"), psycopg.InterfaceError("x"),
                  db.DatabaseUnavailable("x"), psycopg.errors.TooManyConnections("x")):
        assert db.is_unavailable_error(error)
    timeout = error_for_exception(psycopg.errors.QueryCanceled("synthetic"))
    assert (timeout.status, timeout.code) == (503, "query_timeout")


# ---- Database --------------------------------------------------------------------------------------------

@needs_db
def test_every_mapped_metric_has_a_rebuild_target(env):
    metrics = {metric for metric, _, _ in importer.QUANTITIES.values()} | {"sleep.session", "sleep.stage",
                                                                         "activity.workout"}
    targets = {metric: sql(env, "SELECT device_sync.rebuild_target(%s)", (metric,))[0][0] for metric in metrics}
    without = {metric for metric, target in targets.items() if target is None}
    assert without == {"body_composition.fat_percentage", "body_composition.waist_circumference"}  # read directly
    assert {t for t in targets.values() if t} == set(wellbeing_refresh.REFRESH_METRICS)


@needs_db
def test_interrupted_rebuild_is_continued(env, monkeypatch):
    store(env, batch([heart_rate("2026-10-01T06:00:00+00:00"),
                      steps("2026-10-01T09:00:00+00:00", "2026-10-01T09:30:00+00:00", 3000)]))
    settings = Settings.from_env(env)
    real = wellbeing_refresh.refresh_one

    def crash_on_activity(conn, subject, name, *rest):
        if name == "activity":
            raise RuntimeError("synthetic crash")
        return real(conn, subject, name, *rest)

    with jobs.Worker(settings) as worker:
        assert worker.acquire()
        with monkeypatch.context() as patch:
            patch.setattr(wellbeing_refresh, "refresh_one", crash_on_activity)
            report = worker.import_device_batches()
            assert report["batches"] == 1 and report["rebuild_failed"] == ["activity"]
            assert worker.import_device_batches() is None  # paused, not retried in a loop
        assert hr_days(env, "2026-10-01", "2026-10-01") == ["2026-10-01"]  # the other metric is not held up
        assert marks(env) == [("activity", d) for d in ("2026-09-30", "2026-10-01", "2026-10-02")]
        assert step_total(env, "2026-10-01") is None
        worker.import_paused_until = 0
        report = worker.import_device_batches()  # no batch waits: the marks alone are work
        assert report["batches"] == 0 and set(report["rebuilt"]["alex"]) == {"activity"}
        assert worker.import_device_batches() is None
    assert step_total(env, "2026-10-01") == Decimal(3000) and marks(env) == []


@needs_db
def test_a_day_marked_again_during_its_rebuild_stays_marked(env, monkeypatch):
    store(env, batch([heart_rate("2026-10-05T06:00:00+00:00")]))
    real = wellbeing_refresh.refresh_one

    def new_data_arrives(*args):
        result = real(*args)
        sql(env, "UPDATE device_sync.rebuild_days SET marked_at = clock_timestamp() WHERE day = '2026-10-05'")
        return result

    with db.connect(Settings.from_env(env), "stats_writer") as conn:
        with monkeypatch.context() as patch:
            patch.setattr(wellbeing_refresh, "refresh_one", new_data_arrives)
            importer.run(conn, "cli:test")
        assert marks(env) == [("heart_rate", "2026-10-05")]
        importer.run(conn, "cli:test")
    assert marks(env) == []


@needs_db
def test_distant_samples_rebuild_only_their_days(env):
    store(env, batch([heart_rate("2012-01-01T06:00:00+00:00"), heart_rate("2026-10-10T06:00:00+00:00")]))
    result = cli(env, "device-sync", "import")
    assert result.returncode == 0, result.stderr
    ranges = [line.split("rebuilding ")[1] for line in result.stderr.splitlines() if "rebuilding heart_rate" in line]
    assert ranges == ["heart_rate 2011-12-31..2012-01-02", "heart_rate 2026-10-09..2026-10-11"]
    assert hr_days(env, "2012-01-01", "2012-01-01") and hr_days(env, "2026-10-10", "2026-10-10")


@needs_db
def test_a_replacement_rebuilds_the_day_it_leaves(env):
    store(env, batch([heart_rate("2026-08-01T12:00:00+00:00", sync_id="moved", version=1)]))
    assert cli(env, "device-sync", "import").returncode == 0
    assert hr_days(env, "2026-08-01", "2026-08-20") == ["2026-08-01"]
    store(env, batch([heart_rate("2026-08-20T12:00:00+00:00", sync_id="moved", version=2)]))
    assert cli(env, "device-sync", "import").returncode == 0
    assert hr_days(env, "2026-08-01", "2026-08-20") == ["2026-08-20"]


@needs_db
def test_bad_batches_do_not_block_later_ones(env):
    nul = heart_rate("2026-09-01T06:00:00+00:00")
    nul["metadata"] = {"note": "a\x00b"}
    far_future = heart_rate("2026-09-02T06:00:00+00:00")
    far_future["start"] = far_future["end"] = 10 ** 30       # not a date
    not_json = heart_rate("2026-09-02T06:00:00+00:00")
    not_json["metadata"] = {"x": float("nan")}               # Python reads it, JSONB does not
    first = store(env, batch([nul]))
    bad = [store(env, batch([far_future])), store(env, batch([not_json]))]
    last = store(env, batch([heart_rate("2026-09-03T06:00:00+00:00")]))
    with jobs.Worker(Settings.from_env(env)) as worker:
        assert worker.acquire()
        report = worker.import_device_batches()
    assert (report["batches"], report["failed"]) == (2, 2)
    states = dict((pk, (status, code)) for pk, status, code in sql(
        env, "SELECT batch_pk, status, error_code FROM device_sync.batch_imports WHERE batch_pk = ANY(%s)",
        ([first, *bad, last],)))
    assert states == {first: ("imported", None), bad[0]: ("failed", "invalid_batch"),
                      bad[1]: ("failed", "rejected_by_database"), last: ("imported", None)}
    assert hr_days(env, "2026-09-01", "2026-09-03") == ["2026-09-01", "2026-09-03"]

    again = cli(env, "device-sync", "import", "--retry-failed", "--quiet")
    assert again.returncode == 0 and "failed batches to try again: 2" in again.stdout and "failed 2" in again.stdout


@needs_db
def test_timeout_pauses_the_import_and_keeps_the_batch(env, monkeypatch):
    pk = store(env, batch([heart_rate("2026-09-10T06:00:00+00:00")]))

    def timeout(*_):
        raise psycopg.errors.QueryCanceled("synthetic timeout")

    with jobs.Worker(Settings.from_env(env)) as worker:
        assert worker.acquire()
        with monkeypatch.context() as patch:
            patch.setattr(importer, "import_one", timeout)
            assert worker.import_device_batches() is None and worker.import_paused_until > 0
        worker.import_paused_until = 0
        assert worker.import_device_batches()["batches"] == 1
    assert sql(env, "SELECT status FROM device_sync.batch_imports WHERE batch_pk = %s", (pk,)) == [("imported",)]


@needs_db
def test_a_worker_of_another_version_leaves_the_marks(env, tmp_path, caplog):
    """During an update the old worker still runs after the migration: it must not consume the
    days the migration marked."""
    store(env, batch([heart_rate("2026-09-20T06:00:00+00:00")]))
    old_schema = tmp_path / "schema"
    old_schema.mkdir()
    for path in sorted(SCHEMA.glob("*.sql"))[:-1]:
        shutil.copy(path, old_schema)
    with jobs.Worker(Settings.from_env({**env, "HEALTH_SCHEMA_DIR": str(old_schema)})) as old_worker:
        assert old_worker.acquire()
        assert old_worker.import_device_batches() is None and old_worker.import_device_batches() is None
    assert len([r for r in caplog.records if "device sync import waits" in r.getMessage()]) == 1
    with jobs.Worker(Settings.from_env(env)) as worker:
        assert worker.acquire() and worker.import_device_batches()["batches"] == 1


def test_fractional_sync_versions_are_kept():
    for sent, stored in ((1798189440.62486, 1798189440), (3, 3), ("7", 7), (float("nan"), None), (True, None), ("x", None)):
        assert importer._version(sent) == stored


@needs_db
def test_activity_refresh_follows_the_home_time_zone(env):
    store(env, batch([steps("2026-07-01T23:10:00+00:00", "2026-07-01T23:20:00+00:00", 500)]))
    assert cli(env, "device-sync", "import").returncode == 0
    assert step_total(env, "2026-07-01") == 500 and step_total(env, "2026-07-02") is None
    try:
        sql(env, "UPDATE health.subjects SET home_timezone = 'Europe/Berlin' WHERE subject_key = 'alex'")
        result = cli(env, "stats", "refresh", "--subject", "alex", "--metric", "activity")
        assert result.returncode == 0 and "apple-health-sync-v1" in result.stdout, result.stderr
        assert step_total(env, "2026-07-01") is None and step_total(env, "2026-07-02") == 500
    finally:
        sql(env, "UPDATE health.subjects SET home_timezone = 'UTC' WHERE subject_key = 'alex'")
    assert sql(env, "SELECT (SELECT count(*) FROM wellbeing.activity_hour_evidence) + "
                    "(SELECT count(*) FROM wellbeing.activity_day_evidence)") == [(0,)]


@needs_db
def test_blood_pressure_arriving_in_two_batches_becomes_one_reading(env):
    def pressure(kind, value, **kw):
        return sample(f"HKQuantityTypeIdentifierBloodPressure{kind}", "2026-06-01T07:00:00+00:00", value=value,
                      unit="mmHg", **kw)

    def readings():
        assert cli(env, "device-sync", "import").returncode == 0
        return [(int(s), int(d), flags) for s, d, flags in sql(
            env, "SELECT systolic, diastolic, flags FROM wellbeing.bp_measurements WHERE subject_key = 'alex'")]

    diastolic = str(uuid.uuid4())
    store(env, batch([pressure("Systolic", 128, sync_id="bp-s", version=1)]))
    assert readings() == []
    store(env, batch([pressure("Diastolic", 82, sample_uuid=diastolic)]))
    assert readings() == [(128, 82, ["offset_assumed", "paired_by_time"])]
    store(env, batch([pressure("Systolic", 126, sync_id="bp-s", version=2)]))  # corrected in the source app
    assert readings() == [(126, 82, ["offset_assumed", "paired_by_time"])]
    store(env, batch(deleted=[(diastolic, "HKQuantityTypeIdentifierBloodPressureDiastolic")]))
    assert readings() == []


WEIGHT, BODY_FAT = "HKQuantityTypeIdentifierBodyMass", "HKQuantityTypeIdentifierBodyFatPercentage"
SCALE = "com.example.scale"


def weigh_in(day: str, weight, sync_id: str, version: int = 5, **kw) -> list[dict]:
    """A scale app's samples of one weigh-in: one sync identifier and version for both types."""
    at = f"{day}T07:00:00+00:00"
    return [sample(WEIGHT, at, value=weight, unit="kg", source=SCALE, sync_id=sync_id, version=version, **kw),
            sample(BODY_FAT, at, value=20.5, unit="%", source=SCALE, sync_id=sync_id, version=version)]


def weights(env) -> list[tuple[str, Decimal]]:
    return [(str(day), value) for day, value in sql(
        env, "SELECT day, value_num FROM wellbeing.weight_days WHERE subject_key = 'alex' ORDER BY day")]


@needs_db
def test_samples_of_other_types_with_the_same_identifier_are_no_replacements(env):
    store(env, batch(weigh_in("2026-05-01", 70.5, "w-1")))
    assert cli(env, "device-sync", "import").returncode == 0
    assert weights(env) == [("2026-05-01", Decimal("70.5"))]
    store(env, batch(weigh_in("2026-05-01", 70.1, "w-1", version=6)[:1]))  # a correction of the weight only
    assert cli(env, "device-sync", "import").returncode == 0
    assert weights(env) == [("2026-05-01", Decimal("70.1"))]
    assert sql(env, "SELECT count(*) FROM health.observations WHERE subject_key = 'alex' AND is_preferred "
                    "AND metric = 'body_composition.fat_percentage'") == [(1,)]


@needs_db
def test_upgrade_restores_only_wrongly_hidden_samples(tmp_path):
    """Migration 018 over data imported with the rule of 016: the weight comes back, a real
    replacement and a deleted sample do not."""
    old_schema = tmp_path / "schema"
    old_schema.mkdir()
    for path in sorted(SCHEMA.glob("*.sql")):
        if path.name < "018":
            shutil.copy(path, old_schema)
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path / "s")))
    try:
        old = {**environment, "HEALTH_SCHEMA_DIR": str(old_schema)}
        assert cli(old, "db", "migrate").returncode == 0
        sql(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        sql(environment, """INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint,
                                created_by) VALUES ('alex', 'Synthetic phone', %s, %s, 'abcd', 'test')""",
            (uuid.uuid4(), "b" * 64))
        gone = str(uuid.uuid4())
        store(environment, batch(weigh_in("2026-05-01", 71, "w-1", version=4)[:1]))
        store(environment, batch([*weigh_in("2026-05-01", 70.5, "w-1"), *weigh_in("2026-05-02", 70.4, "w-2"),
                                  *weigh_in("2026-05-03", 70.3, "w-3", sample_uuid=gone)]))
        store(environment, batch(deleted=[(gone, WEIGHT)]))
        assert cli(old, "device-sync", "import").returncode == 0
        assert weights(environment) == []  # the defect

        assert cli(environment, "db", "migrate").returncode == 0
        assert cli(environment, "device-sync", "import").returncode == 0
        assert weights(environment) == [("2026-05-01", Decimal("70.5")), ("2026-05-02", Decimal("70.4"))]
        assert marks(environment) == []
    finally:
        drop_test_database(environment)


@needs_db
def test_upgrade_marks_synced_days_and_drops_their_evidence_links(tmp_path):
    """A 015 database whose rebuild was lost: after the migration the next run repairs it."""
    old_schema = tmp_path / "schema"
    old_schema.mkdir()
    for path in sorted(SCHEMA.glob("*.sql")):
        if path.name < "016":
            shutil.copy(path, old_schema)
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path / "s")))
    try:
        result = cli({**environment, "HEALTH_SCHEMA_DIR": str(old_schema)}, "db", "migrate")
        assert result.returncode == 0, result.stderr
        sql(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        sql(environment, """INSERT INTO device_sync.connections (subject_key, label, user_id, token_sha256, token_hint,
                                created_by) VALUES ('alex', 'Synthetic phone', %s, %s, 'abcd', 'test')""",
            (uuid.uuid4(), "b" * 64))
        body = batch([steps("2026-11-01T09:00:00+00:00", "2026-11-01T09:30:00+00:00", 1200),
                      heart_rate("2026-11-01T06:00:00+00:00")])
        pk = store(environment, body)
        records, _ = importer.read_batch(body)
        sql(environment, "SELECT device_sync.import_batch(%s, %s, '[]', 'test')", (pk, json.dumps(records)))
        # An activity series of the old code with evidence, and an export series that must keep its links.
        sql(environment, """INSERT INTO wellbeing.activity_sources VALUES
                ('alex', repeat('1', 64), 'Apple Health', 'app', 'apple-health-sync-v1', 'source'),
                ('alex', repeat('2', 64), 'Watch', 'export', 'activity-v1', 'source')""")
        for key in ("1", "2"):
            sql(environment, "INSERT INTO wellbeing.activity_days (subject_key, source_key, day, metric, unit, value_num) "
                             "VALUES ('alex', repeat(%s, 64), '2026-11-01', 'steps', 'count', 1)", (key,))
            sql(environment, "INSERT INTO wellbeing.activity_day_evidence SELECT 'alex', repeat(%s, 64), '2026-11-01', "
                             "'steps', min(id) FROM health.source_records", (key,))

        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        assert sql(environment, "SELECT DISTINCT source_key FROM wellbeing.activity_day_evidence") == [("2" * 64,)]
        assert len(marks(environment)) == 6
        assert cli(environment, "device-sync", "import").returncode == 0
        assert marks(environment) == [] and hr_days(environment, "2026-11-01", "2026-11-01") == ["2026-11-01"]
        assert sql(environment, "SELECT source_key, value_num FROM wellbeing.activity_days WHERE value_num <> 1200") == [
            ("2" * 64, Decimal(1))]  # the stale synced row is replaced, the export row untouched
    finally:
        drop_test_database(environment)

