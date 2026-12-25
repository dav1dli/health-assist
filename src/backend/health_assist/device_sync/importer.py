"""Import of stored PulsHealth batches into wellbeing data (wellbeing.md §2.4).

The job worker runs ``run`` when it is idle (and ``device-sync import`` runs it on demand), as
``health_stats_writer``. For each batch not yet imported, oldest first:

1. Decode and validate the body (protocol.py). A batch that cannot be read, or whose data the
   database rejects, is recorded as failed (``device_sync.fail_batch``) and skipped, so it never
   holds up the batches behind it; ``device-sync import --retry-failed`` tries it again.
2. Normalize every sample (``normalize``): one source record (Apple Health UUID as record key,
   the sync identifier and version as native id and record version, the sample without the
   fields kept in columns as payload) and, for a mapped type, one wellbeing observation as
   reported (raw unit kept; ``%`` fractions such as 0.97 become 97 with a flag).
3. ``device_sync.import_batch`` stores them as one source file and applies replacements (a
   newer sync version of the same measurement) and deletions by marking observations not
   preferred. Nothing is removed. The same transaction marks the days whose derived rows are
   now out of date (``device_sync.rebuild_days``).
4. After the batches, the marked days are rebuilt: the stats refresh of sleep, weight, heart
   rate, SpO₂ and blood pressure, and the Apple Health activity series (activity.py). A mark is
   removed only after its day is rebuilt, so the next run continues an interrupted rebuild.

Offsets: PulsHealth reports the phone's time zone at sync time, not at measurement, so no
offset is stored and the derivations use the home time zone (``offset_assumed``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Callable

import psycopg
from psycopg.types.json import Jsonb

from .. import db
from ..wellbeing import refresh as wellbeing_refresh
from . import protocol

log = logging.getLogger("health_assist.device_sync")

INGEST = "apple_health_sync"
DEVICE = "Apple Health"
BATCHES_PER_RUN = 50
MERGE_GAP_DAYS = 7      # marked days at most this far apart are rebuilt as one range
MAX_RANGE_DAYS = 366
# Characters PostgreSQL cannot store in text or JSONB: NUL and unpaired surrogates.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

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
WORKOUT_TYPE = "HKWorkoutTypeIdentifier"
SESSION_VALUE = "recorded_sleep_session"  # sleep.py: an in-bed sample is a recorded session
COLUMN_FIELDS = frozenset({"kind", "uuid", "type", "start", "end", "value", "unit", "sourceBundleID"})

class InvalidSample(ValueError):
    pass


def semantic_key(sample_uuid: str) -> str:
    """Observation key of one Apple Health sample (stable across batches and connections)."""
    return hashlib.sha256(f"{INGEST}:{sample_uuid.lower()}".encode()).hexdigest()


def _storable(value):
    """``value`` with every character PostgreSQL cannot store replaced by U+FFFD, in nested
    strings and keys too. The original stays in the stored batch (and in the record hash)."""
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value)
    if isinstance(value, dict):
        return {_storable(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item) for item in value]
    return value


def _instant(value) -> datetime:
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _text(value, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _version(value) -> int | None:
    """A sync version as an integer; Huawei Health sends a time with fractions of a second, whose
    fraction is dropped (equal versions: the newer import wins)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, (float, str)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        return int(number) if number.is_finite() and abs(number) < 2 ** 62 else None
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
    if type_ == WORKOUT_TYPE and kind == "workout" and isinstance(sample.get("workout"), dict):
        return {"metric": "activity.workout", "value_text": _text(sample["workout"].get("activityType"), 200) or "other",
                "value_num": None, "unit": "interval", "raw_unit": None, "unit_status": "confirmed", "flags": {}}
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
    record_hash = hashlib.sha256(json.dumps(sample, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    sample = _storable(sample)
    uuid = sample["uuid"].lower()
    start_ms = int(sample["start"])
    end_value = sample.get("end")
    end_ms = int(end_value) if isinstance(end_value, (int, float)) and not isinstance(end_value, bool) else start_ms
    if end_ms < start_ms:
        raise InvalidSample("end before start")
    metadata = sample.get("metadata") if isinstance(sample.get("metadata"), dict) else {}
    source = _text(sample.get("sourceBundleID"), 200) or "unknown"
    record = {
        "record_key": uuid, "record_hash": record_hash,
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


def pending(conn, limit: int) -> list[dict]:
    return conn.execute(
        """SELECT b.id FROM device_sync.batches b
            WHERE NOT EXISTS (SELECT 1 FROM device_sync.batch_imports i WHERE i.batch_pk = b.id)
            ORDER BY b.received_at, b.id LIMIT %s""", (limit,)).fetchall()


def has_work(conn) -> bool:
    """Whether a batch waits for its import or a day for its rebuild."""
    return bool(pending(conn, 1)) or conn.execute(
        "SELECT EXISTS (SELECT 1 FROM device_sync.rebuild_days) AS found").fetchone()["found"]


def _fail(conn, batch_pk: int, code: str, actor: str, exc: Exception) -> dict:
    conn.rollback()
    with conn.transaction():
        conn.execute("SELECT device_sync.fail_batch(%s, %s, %s)", (batch_pk, code, actor))
    log.warning("device sync batch %s not importable (%s): %s", batch_pk, code, type(exc).__name__)
    return {"status": "failed"}


def _rejects_data(exc: psycopg.Error) -> bool:
    """The database refused these values (type, range, constraint, size): the same batch would
    fail again. Anything else (connection, timeout, privileges) says nothing about the batch."""
    return isinstance(exc, (psycopg.DataError, psycopg.IntegrityError)) or (exc.sqlstate or "").startswith("54")


def import_one(conn, batch_pk: int, actor: str) -> dict:
    """Import one batch in its own transaction; returns the function's answer. A batch that
    cannot be read or that the database rejects is recorded as failed."""
    row = conn.execute("SELECT body_gzip FROM device_sync.batches WHERE id = %s", (batch_pk,)).fetchone()
    try:
        records, deleted = read_batch(row["body_gzip"])
    except (protocol.Refused, InvalidSample, ValueError, KeyError, TypeError, ArithmeticError, OSError,
            RecursionError) as exc:
        return _fail(conn, batch_pk, "invalid_batch", actor, exc)
    conn.commit()  # end the read so the import below is its own committed transaction
    try:
        with conn.transaction():
            return conn.execute("SELECT device_sync.import_batch(%s, %s, %s, %s) AS r",
                                (batch_pk, Jsonb(records), Jsonb(deleted), actor)).fetchone()["r"]
    except psycopg.Error as exc:
        if not _rejects_data(exc):
            raise
        return _fail(conn, batch_pk, "rejected_by_database", actor, exc)


def day_ranges(days: list[date]) -> list[tuple[date, date]]:
    """Inclusive ranges covering ``days``: nearby days share a range, distant ones do not, so
    one old sample never causes a rebuild of the years in between."""
    ranges: list[tuple[date, date]] = []
    for day in sorted(set(days)):
        if ranges and (day - ranges[-1][1]).days <= MERGE_GAP_DAYS and (day - ranges[-1][0]).days < MAX_RANGE_DAYS:
            ranges[-1] = (ranges[-1][0], day)
        else:
            ranges.append((day, day))
    return ranges


def rebuild_marked(conn, progress: Callable[[str], None]) -> tuple[dict, list[str]]:
    """Rebuild every marked day; returns ``({subject: {target: {start, end, rows}}}, failed
    targets)``. A failing target keeps its marks and does not stop the others."""
    conn.rollback()
    marks: dict[tuple[str, str], dict[date, datetime]] = defaultdict(dict)
    for row in conn.execute("SELECT subject_key, target, day, marked_at FROM device_sync.rebuild_days "
                            "ORDER BY subject_key, target, day").fetchall():
        marks[(row["subject_key"], row["target"])][row["day"]] = row["marked_at"]
    conn.commit()
    done: dict[str, dict] = {}
    failed: list[str] = []
    for (subject, target), days in marks.items():
        try:
            for start, end in day_ranges(list(days)):
                progress(f"rebuilding {target} {start}..{end}")
                result = wellbeing_refresh.refresh_one(conn, subject, target, start, end, progress)
                rebuilt = [(day, marked) for day, marked in days.items() if start <= day <= end]
                with conn.transaction():
                    # Only the marks seen above: a day marked again meanwhile stays marked.
                    conn.execute(
                        """DELETE FROM device_sync.rebuild_days r USING unnest(%s::date[], %s::timestamptz[]) AS s(day, marked_at)
                            WHERE r.subject_key = %s AND r.target = %s AND r.day = s.day AND r.marked_at = s.marked_at""",
                        ([day for day, _ in rebuilt], [marked for _, marked in rebuilt], subject, target))
                item = done.setdefault(subject, {}).setdefault(target, {"start": start.isoformat(), "rows": 0})
                item["end"] = end.isoformat()
                item["rows"] += result["rows_written"]
        except Exception as exc:  # noqa: BLE001 - one metric must not hold up the others
            if db.is_unavailable_error(exc):
                raise
            conn.rollback()
            log.error("device sync rebuild of %s raised %s; its days stay marked", target, type(exc).__name__)
            log.debug("device sync rebuild exception", exc_info=exc)
            progress(f"rebuilding {target} failed ({type(exc).__name__}); its days stay marked for the next run")
            failed.append(target)
    return done, failed


def run(conn: psycopg.Connection, actor: str, limit: int = BATCHES_PER_RUN,
        progress: Callable[[str], None] | None = None) -> dict:
    """Import up to ``limit`` pending batches, then rebuild every marked day (also those left by
    an interrupted run). Returns counts. ``progress`` receives one line per step: batch ids,
    counts, metric names and days only."""
    say = progress or (lambda line: None)
    report = {"batches": 0, "failed": 0, "records": 0, "observations": 0, "repeated": 0, "superseded": 0,
              "deleted": 0, "rebuilt": {}, "rebuild_failed": []}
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
    report["rebuilt"], report["rebuild_failed"] = rebuild_marked(conn, say)
    if report["batches"] or report["failed"]:
        log.info("device sync import: %d batch(es), %d failed, %d observations", report["batches"], report["failed"],
                 report["observations"])
    return report


def retry_failed(conn) -> int:
    """Count failed batches as not imported again; returns how many."""
    with conn.transaction():
        return int(conn.execute("SELECT device_sync.retry_failed() AS n").fetchone()["n"])


def available(conn) -> bool:
    """Whether the schema has the import with rebuild marks (migration 016)."""
    return conn.execute("SELECT to_regclass('device_sync.rebuild_days') IS NOT NULL AS ok").fetchone()["ok"]
