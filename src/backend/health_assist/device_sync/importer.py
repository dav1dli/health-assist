"""Import of stored PulsHealth batches into wellbeing data (wellbeing.md §2.4).

The job worker runs ``run`` when it is idle (and ``device-sync import`` runs it on demand), as
``health_stats_writer``. For each batch not yet imported, oldest first:

1. Decode and validate the body (protocol.py); a batch that cannot be read is recorded as
   failed (``device_sync.fail_batch``) and never retried.
2. Normalize every sample (``normalize``): one source record (Apple Health UUID as record key,
   the sync identifier and version as native id and record version, the sample without the
   fields kept in columns as payload) and, for a mapped type, one wellbeing observation as
   reported (raw unit kept; ``%`` fractions such as 0.97 become 97 with a flag).
3. ``device_sync.import_batch`` stores them as one source file and applies replacements (a
   newer sync version of the same measurement) and deletions by marking observations not
   preferred. Nothing is removed.
4. After the batches, the affected days are rebuilt: the stats refresh of sleep, weight,
   heart rate, SpO₂ and blood pressure, and the Apple Health activity series (activity.py).

Offsets: PulsHealth reports the phone's time zone at sync time, not at measurement, so no
offset is stored and the derivations use the home time zone (``offset_assumed``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from ..wellbeing import refresh as wellbeing_refresh
from . import activity, protocol

log = logging.getLogger("health_assist.device_sync")

INGEST = "apple_health_sync"
DEVICE = "Apple Health"
BATCHES_PER_RUN = 50

# HealthKit type -> (metric, canonical unit, raw units confirming it, percent fraction).
QUANTITIES = {
    "HKQuantityTypeIdentifierHeartRate": ("heart_rate.dynamic", "bpm", {"count/min", "bpm", "/min"}),
    "HKQuantityTypeIdentifierRestingHeartRate": ("heart_rate.resting", "bpm", {"count/min", "bpm", "/min"}),
    "HKQuantityTypeIdentifierOxygenSaturation": ("oxygen_saturation", "%", {"%"}),
    "HKQuantityTypeIdentifierBodyMass": ("body_weight", "kg", {"kg"}),
    "HKQuantityTypeIdentifierBodyFatPercentage": ("body_composition.fat_percentage", "%", {"%"}),
    "HKQuantityTypeIdentifierWaistCircumference": ("body_composition.waist_circumference", "cm", {"cm"}),
    "HKQuantityTypeIdentifierBloodPressureSystolic": ("blood_pressure.systolic", "mmHg", {"mmHg"}),
    "HKQuantityTypeIdentifierBloodPressureDiastolic": ("blood_pressure.diastolic", "mmHg", {"mmHg"}),
    "HKQuantityTypeIdentifierStepCount": ("activity.steps", "count", {"count"}),
    "HKQuantityTypeIdentifierActiveEnergyBurned": ("activity.move", "kcal", {"kcal", "Cal"}),
    "HKQuantityTypeIdentifierAppleExerciseTime": ("activity.exercise", "min", {"min"}),
}
SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
SLEEP_VALUES = {
    0: "HKCategoryValueSleepAnalysisInBed",
    1: "HKCategoryValueSleepAnalysisAsleepUnspecified",
    2: "HKCategoryValueSleepAnalysisAwake",
    3: "HKCategoryValueSleepAnalysisAsleepCore",
    4: "HKCategoryValueSleepAnalysisAsleepDeep",
    5: "HKCategoryValueSleepAnalysisAsleepREM",
}
SESSION_VALUE = "recorded_sleep_session"  # sleep.py: an in-bed sample is a recorded session
COLUMN_FIELDS = frozenset({"kind", "uuid", "type", "start", "end", "value", "unit", "sourceBundleID"})

# Observation metric -> what to rebuild afterwards.
REFRESH_OF = {
    "sleep.session": "sleep", "sleep.stage": "sleep", "body_weight": "weight",
    "heart_rate.dynamic": "heart_rate", "heart_rate.resting": "heart_rate", "oxygen_saturation": "spo2",
    "blood_pressure.systolic": "blood_pressure", "blood_pressure.diastolic": "blood_pressure",
    "activity.steps": "activity", "activity.move": "activity", "activity.exercise": "activity",
}


class InvalidSample(ValueError):
    pass


def semantic_key(sample_uuid: str) -> str:
    """Observation key of one Apple Health sample (stable across batches and connections)."""
    return hashlib.sha256(f"{INGEST}:{sample_uuid.lower()}".encode()).hexdigest()


def _instant(value) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _text(value, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _version(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, (float, str)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        return int(number) if number == number.to_integral_value() and abs(number) < 2 ** 62 else None
    return None


def _decimal(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    return number if number.is_finite() else None


def device_code(sample: dict) -> str:
    """``Apple Health`` or ``Apple Health/<model>``; never the device's name (personal)."""
    device = sample.get("device")
    model = _text(device.get("model"), 60) if isinstance(device, dict) else None
    return f"{DEVICE}/{model}" if model else DEVICE


def _observation(sample: dict) -> dict | None:
    """The observation fields of a mapped sample, or None for an unmapped type."""
    kind, type_ = sample.get("kind"), sample["type"]
    if type_ == SLEEP_TYPE and kind == "category":
        label = SLEEP_VALUES.get(sample.get("category"))
        if label is None:
            label = f"HKCategoryValueSleepAnalysis:{sample.get('category')}"
        session = label == SLEEP_VALUES[0]
        return {"metric": "sleep.session" if session else "sleep.stage",
                "value_text": SESSION_VALUE if session else label, "value_num": None, "unit": "interval",
                "raw_unit": None, "unit_status": "confirmed", "flags": {}}
    mapped = QUANTITIES.get(type_)
    if mapped is None or kind != "quantity":
        return None
    metric, canonical, aliases = mapped
    value = _decimal(sample.get("value"))
    if value is None:
        raise InvalidSample("quantity without a number")
    raw_unit = _text(sample.get("unit"), 100)
    flags = {}
    if raw_unit is None:
        unit, status = canonical, "unverified"
    elif raw_unit in aliases:
        unit, status = canonical, "confirmed"
        if canonical == "%" and 0 < value <= 1:
            value, flags = value * 100, {"converted": "fraction_to_percent"}
    else:
        unit, status = raw_unit, "confirmed"  # kept as reported; derivations exclude it (unit_not_…)
    return {"metric": metric, "value_text": None, "value_num": format(value.normalize(), "f"),
            "unit": unit, "raw_unit": raw_unit, "unit_status": status, "flags": flags}


def normalize(sample: dict) -> dict:
    """One record (and optional observation) of a validated sample line."""
    uuid = sample["uuid"].lower()
    start_ms = int(sample["start"])
    end_value = sample.get("end")
    end_ms = int(end_value) if isinstance(end_value, (int, float)) and not isinstance(end_value, bool) else start_ms
    if end_ms < start_ms:
        raise InvalidSample("end before start")
    metadata = sample.get("metadata") if isinstance(sample.get("metadata"), dict) else {}
    source = _text(sample.get("sourceBundleID"), 200) or "unknown"
    record = {
        "record_key": uuid, "record_hash": hashlib.sha256(json.dumps(sample, sort_keys=True, separators=(",", ":"))
                                                          .encode()).hexdigest(),
        "type_code": sample["type"][:200], "device_code": device_code(sample), "source_code": source,
        "source_version": _text(sample.get("sourceVersion"), 200),
        "start_at": _instant(start_ms).isoformat(), "end_at": _instant(end_ms).isoformat(),
        "start_ms": start_ms, "end_ms": end_ms,
        "native_id": _text(metadata.get("HKMetadataKeySyncIdentifier"), 500),
        "record_version": _version(metadata.get("HKMetadataKeySyncVersion")),
        "payload": {k: v for k, v in sample.items() if k not in COLUMN_FIELDS},
        "semantic_key": None, "metric": None,
    }
    observation = _observation(sample)
    if observation is not None:
        record.update(observation, semantic_key=semantic_key(uuid))
    return record


def read_batch(body_gzip: bytes) -> tuple[list[dict], list[str]]:
    """(records, deletion semantic keys) of one stored batch; protocol.Refused or
    InvalidSample when it cannot be read."""
    decoded = protocol.decode_body(bytes(body_gzip), "gzip")
    protocol.parse_batch(decoded)  # framing, counts and sample shape
    lines = [line for line in decoded.decode("utf-8").split("\n") if line.strip()]
    header = json.loads(lines[0])
    samples = int(header.get("sampleCount") or 0)
    deletions = int(header.get("deletionCount") or 0)
    records = [normalize(json.loads(line)) for line in lines[1:1 + samples]]
    deleted = [semantic_key(json.loads(line)["deleted"]["uuid"]) for line in lines[1 + samples:1 + samples + deletions]]
    return records, deleted


def _widen(ranges: dict, name: str, first: datetime, last: datetime) -> None:
    low, high = ranges.get(name, (first, last))
    ranges[name] = (min(low, first), max(high, last))


def affected(records: list[dict], deleted_ranges: dict) -> dict[str, tuple[datetime, datetime]]:
    """Rebuild targets (refresh metric or ``activity``) with the instants they cover."""
    ranges: dict[str, tuple[datetime, datetime]] = {}
    for record in records:
        target = REFRESH_OF.get(record["metric"])
        if target:
            _widen(ranges, target, datetime.fromisoformat(record["start_at"]), datetime.fromisoformat(record["end_at"]))
    for metric, (first, last) in (deleted_ranges or {}).items():
        target = REFRESH_OF.get(metric)
        if target and first:
            _widen(ranges, target, datetime.fromisoformat(first), datetime.fromisoformat(last or first))
    return ranges


def pending(conn, limit: int) -> list[dict]:
    return conn.execute(
        """SELECT b.id, b.subject_key FROM device_sync.batches b
            WHERE NOT EXISTS (SELECT 1 FROM device_sync.batch_imports i WHERE i.batch_pk = b.id)
            ORDER BY b.received_at, b.id LIMIT %s""", (limit,)).fetchall()


def import_one(conn, batch_pk: int, actor: str) -> dict:
    """Import one batch in its own transaction; returns the function's answer plus the rebuild
    ranges. A batch that cannot be read is recorded as failed."""
    row = conn.execute("SELECT body_gzip FROM device_sync.batches WHERE id = %s", (batch_pk,)).fetchone()
    try:
        records, deleted = read_batch(row["body_gzip"])
    except (protocol.Refused, InvalidSample, ValueError, KeyError, TypeError) as exc:
        conn.rollback()
        with conn.transaction():
            conn.execute("SELECT device_sync.fail_batch(%s, %s, %s)", (batch_pk, "invalid_batch", actor))
        log.warning("device sync batch %s not importable: %s", batch_pk, type(exc).__name__)
        return {"status": "failed"}
    conn.commit()  # end the read so the import below is its own committed transaction
    with conn.transaction():
        result = conn.execute("SELECT device_sync.import_batch(%s, %s, %s, %s) AS r",
                              (batch_pk, Jsonb(records), Jsonb(deleted), actor)).fetchone()["r"]
    result["ranges"] = affected(records, result.get("deleted_ranges")) if result["status"] == "imported" else {}
    return result


def _days(first: datetime, last: datetime) -> tuple[date, date]:
    return first.date() - timedelta(days=1), last.date() + timedelta(days=1)


def run(conn: psycopg.Connection, actor: str, limit: int = BATCHES_PER_RUN,
        progress: Callable[[str], None] | None = None) -> dict:
    """Import up to ``limit`` pending batches, then rebuild what they changed. Returns counts.
    ``progress`` receives one line per step: batch ids, counts, metric names and days only."""
    say = progress or (lambda line: None)
    report = {"batches": 0, "failed": 0, "records": 0, "observations": 0, "repeated": 0, "superseded": 0,
              "deleted": 0, "rebuilt": {}}
    targets: dict[str, dict[str, tuple[datetime, datetime]]] = defaultdict(dict)
    batches = pending(conn, limit)
    say(f"device sync import: {len(batches)} batch(es) waiting")
    for number, batch in enumerate(batches, 1):
        conn.rollback()
        began = monotonic()
        result = import_one(conn, batch["id"], actor)
        if result["status"] == "failed":
            report["failed"] += 1
            say(f"batch {number}/{len(batches)} (id {batch['id']}): not importable, marked failed")
            continue
        if result["status"] != "imported":
            say(f"batch {number}/{len(batches)} (id {batch['id']}): already imported")
            continue
        say(f"batch {number}/{len(batches)} (id {batch['id']}): records {result.get('records') or 0}, "
            f"observations {result.get('observations') or 0}, repeated {result.get('repeated') or 0}, "
            f"deleted {result.get('deleted') or 0} ({monotonic() - began:.1f}s)")
        report["batches"] += 1
        for key in ("records", "observations", "repeated", "superseded", "deleted"):
            report[key] += int(result.get(key) or 0)
        for name, (first, last) in result["ranges"].items():
            _widen(targets[batch["subject_key"]], name, first, last)
    conn.rollback()
    for subject, ranges in targets.items():
        done = report["rebuilt"].setdefault(subject, {})
        for name, (first, last) in sorted(ranges.items()):
            start, end = _days(first, last)
            say(f"rebuilding {name} {start}..{end}")
            if name == "activity":
                done[name] = activity.rebuild(conn, subject, start, end, progress)
            else:
                spec = wellbeing_refresh.specs()[name]
                result = wellbeing_refresh.refresh_metric(conn, subject, spec, start, end, progress)
                done[name] = {"start": start.isoformat(), "end": end.isoformat(), "rows": result["rows_written"]}
    if report["batches"] or report["failed"]:
        log.info("device sync import: %d batch(es), %d failed, %d observations", report["batches"], report["failed"],
                 report["observations"])
    return report


def available(conn) -> bool:
    """Whether the schema has the import (migration 015)."""
    return conn.execute("SELECT to_regclass('device_sync.batch_imports') IS NOT NULL AS ok").fetchone()["ok"]
