"""Oxygen saturation (SpO2): derivation (METHOD ``spo2-v1``) and reads.

Same rules as dynamic heart rate (heart_rate.py) for ``oxygen_saturation`` observations:
unit ``%`` (confirmed → ``source``, unverified → ``default``, other confirmed units
excluded), values in (0, 100], one sample per instant (later-recorded wins on a conflict,
``tie_resolved``), day = local date with the home-time-zone fallback. Stored per day:
min, max, sum, count; samples keep their offset.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from . import heart_rate, series
from .refresh import Derived, MetricSpec

METRIC = "oxygen_saturation"


def derive(rows: list[dict], home_zone: str, start: date, end: date) -> Derived:
    return heart_rate.derive_samples(rows, home_zone, start, end, key_metric=METRIC, unit="%",
                                     maximum=Decimal(100))


def load(conn, subject: str, window) -> list[dict]:
    return heart_rate.load_samples(conn, subject, window, SPEC.input_metrics)


def write(conn, subject: str, method: str, derived: Derived) -> int:
    return heart_rate.write_samples(conn, subject, method, derived.rows, "wellbeing.spo2_days",
                                    "wellbeing.spo2_samples", with_offsets=True)


SPEC = MetricSpec(name="spo2", lock="spo2_refresh", tables=("wellbeing.spo2_days",), input_metrics=(METRIC,),
                  margin_days=1, batch_cap=60000, load=load, derive=derive, write=write)

SERIES = heart_rate.sample_series("spo2", "wellbeing.spo2_days")


def read_series(conn, subject: str, start: date, end: date, resolution: str, source: str | None) -> dict:
    result = series.read_series(conn, SERIES, subject, start, end, resolution, source)
    result["unit"] = "%"
    result["statistic"] = "sample_mean_not_time_weighted"
    return result


def day_detail(conn, subject: str, day: date, source: str | None) -> dict:
    return heart_rate.day_samples(conn, subject, day, source, SERIES, "wellbeing.spo2_samples", offsets=True)


def latest(conn, subject: str) -> dict | None:
    """The latest sample of the latest day (best source of that day)."""
    day_row = conn.execute(
        """SELECT day, source_key, ingest_source, device_code, flags, minimum, maximum,
                  round(value_sum / sample_count, 1) AS sample_mean
             FROM wellbeing.spo2_days WHERE subject_key = %s
            ORDER BY day DESC, sample_count DESC, source_key LIMIT 1""", (subject,)).fetchone()
    if day_row is None:
        return None
    sample = conn.execute(
        """SELECT measured_at, value_num FROM wellbeing.spo2_samples WHERE subject_key = %s AND day = %s
              AND source_key = %s ORDER BY measured_at DESC LIMIT 1""",
        (subject, day_row["day"], day_row["source_key"])).fetchone()
    return series.exact({"value": sample["value_num"] if sample else None, "unit": "%", "date": day_row["day"],
                         "measured_at": sample["measured_at"] if sample else None,
                         "day_minimum": day_row["minimum"], "day_maximum": day_row["maximum"],
                         "day_mean": day_row["sample_mean"], "source_key": day_row["source_key"],
                         "source": day_row["ingest_source"], "device_code": day_row["device_code"],
                         "flags": day_row["flags"], "domain": "wellbeing"})
