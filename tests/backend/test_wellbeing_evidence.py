"""Date ranges of the agent's wellbeing reads (synthetic data only): synced samples have an
instant and no collection date, so their day comes from the subject's home time zone."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from conftest import cli, superuser
from psycopg.rows import dict_row
from test_device_sync_import import batch, db as needs_db, env, sample, sql, store  # noqa: F401 - env is a fixture

from health_assist import wellbeing_evidence

pytestmark = needs_db
HEART_RATE = "heart_rate.dynamic"


@pytest.fixture(scope="module")
def conn(env):  # noqa: F811
    sql(env, "UPDATE health.subjects SET home_timezone = 'Europe/Berlin' WHERE subject_key = 'alex'")
    store(env, batch([sample("HKQuantityTypeIdentifierHeartRate", at, value=value, unit="count/min") for at, value in (
        ("2026-12-01T22:59:00+00:00", 60),   # 1 December, 23:59 in Berlin
        ("2026-12-01T23:30:00+00:00", 70),   # 2 December, 00:30 in Berlin
        ("2026-12-02T22:59:59+00:00", 80),   # 2 December, 23:59:59 in Berlin
        ("2026-12-02T23:00:00+00:00", 90))]))  # 3 December, 00:00 in Berlin
    result = cli(env, "device-sync", "import")
    assert result.returncode == 0, result.stdout + result.stderr
    # A manual entry has a collection date and no instant.
    sql(env, "SELECT * FROM wellbeing.add_body_measurement('alex', 'body_weight', '2026-12-02', 70.5, 'test')")
    with superuser(env["HEALTH_DB_NAME"]) as connection:
        connection.row_factory = dict_row
        yield connection


@pytest.mark.parametrize("start, end, values", [
    ("2026-12-02", "2026-12-02", [80, 70]),
    ("2026-12-02", None, [90, 80, 70]),
    (None, "2026-12-02", [80, 70, 60]),
    (None, None, [90, 80, 70, 60]),
    ("2026-12-04", "2026-12-31", []),
])
def test_ranges_find_synced_samples_by_local_day(conn, start, end, values):
    rows = wellbeing_evidence.history(conn, "alex", HEART_RATE, start, end)
    assert [int(Decimal(row["value_num"])) for row in rows] == values
    summary = wellbeing_evidence.summary(conn, "alex", HEART_RATE, start, end)
    assert sum(row["sample_count"] for row in summary) == len(values)


def test_local_dates_are_reported_and_marked_as_assumed(conn):
    row = wellbeing_evidence.history(conn, "alex", HEART_RATE, "2026-12-02", "2026-12-02")[-1]
    assert (row["local_date"], row["local_date_assumed"], row["collection_date"]) == (date(2026, 12, 2), True, None)
    (summary,) = wellbeing_evidence.summary(conn, "alex", HEART_RATE)
    covered = {item["metric"]: item for item in wellbeing_evidence.coverage(conn, "alex")}
    for item in (summary, covered[HEART_RATE]):
        assert (item["first_local_date"], item["last_local_date"]) == (date(2026, 12, 1), date(2026, 12, 3))
        assert item["local_date_assumed"] is True
    assert covered["body_weight"]["local_date_assumed"] is False


def test_a_recorded_collection_date_is_kept(conn):
    (row,) = wellbeing_evidence.history(conn, "alex", "body_weight", "2026-12-02", "2026-12-02")
    assert (row["local_date"], row["local_date_assumed"]) == (date(2026, 12, 2), False)
    assert wellbeing_evidence.history(conn, "alex", "body_weight", "2026-12-03", None) == []
