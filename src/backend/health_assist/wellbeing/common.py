"""Shared wellbeing rules: method versions, offsets, source keys, units, dates.

Everything here is pure (no database), so the derivation rules can be unit-tested.

| Rule | Function |
|---|---|
| One offset parser: ``±HH:MM`` / ``±HHMM`` / ``±HH`` within ±14:00, ``Z``/``UTC`` = 0 | ``parse_offset`` |
| Missing or invalid offset → the subject's home time zone, marked ``offset_assumed`` | ``place`` |
| One source key: sha256 of the canonical (sorted, compact) JSON of the series identity | ``source_key`` |
| Canonical units; unverified units become the canonical unit with ``unit_basis='default'`` | ``unit_basis`` |
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Method versions written by the refresh (wellbeing.md §3.8, §4). A refresh replaces every
# row of its range whatever the method, so a bump never leaves old rows behind.
METHODS = {
    "sleep": "sleep-v7",
    "weight": "weight-v5",
    "blood_pressure": "bp-v3",
    "heart_rate": "heart-rate-v2",
    "spo2": "spo2-v1",
}
ACTIVITY_METHOD = "activity-v1"  # primary data; reported, not recomputed

# "activity": only the Apple Health series (device_sync/activity.py); export rows stay as imported.
REFRESH_METRICS = (*METHODS, "activity")

MIN_DAY = date(1900, 1, 4)
MAX_DAY = date(2099, 12, 29)
MAX_OFFSET_MINUTES = 14 * 60

# Canonical units (data-model.md §5.2). Body weight is always kg.
CANONICAL_UNITS = {
    "body_weight": "kg",
    "body_composition.muscle_mass": "kg",
    "body_composition.fat_percentage": "%",
    "body_composition.total_body_water_percentage": "%",
    "body_composition.waist_circumference": "cm",
    "blood_pressure": "mmHg",
    "heart_rate": "bpm",
    "oxygen_saturation": "%",
    "move": "kcal",
    "exercise": "min",
    "steps": "count",
}

# Flag vocabulary (wellbeing.valid_flags in the schema). ``partial`` remains for activity
# rows (and sleep rows of methods before sleep-v6 until they are refreshed).
FLAGS = frozenset({
    "partial", "overlap_resolved", "tie_averaged", "tie_resolved", "offset_assumed", "split_at_midnight",
    "unit_defaulted", "low_coverage", "inputs_discarded", "sessions_from_stages", "paired_by_time",
    "conflicting_snapshots", "missing_or_invalid_source_value",
    "source_merged_fields", "source_merged_steps", "source_merged_calorie",
})

SOURCE_KEY_PATTERN = r"^[a-f0-9]{64}$"
_SOURCE_KEY = re.compile(SOURCE_KEY_PATTERN)
_OFFSET = re.compile(r"^(?:UTC|GMT)?([+-])([0-9]{2})(?::?([0-9]{2}))?$")


# ---- Offsets and local days -----------------------------------------------------------------

def parse_offset(value) -> int | None:
    """Minutes east of UTC for a fixed offset string, or None when missing or invalid.

    Accepts ``±HH:MM``, ``±HHMM``, ``±HH`` (optionally prefixed ``UTC``/``GMT``) and
    ``Z``/``UTC``/``GMT``; the ISO range is ±14:00 and minutes must be 0-59. Anything else
    (including ``+15:00`` or ``+2400``) is treated as missing."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text in ("Z", "UTC", "GMT"):
        return 0
    match = _OFFSET.fullmatch(text)
    if not match:
        return None
    hours, minutes = int(match.group(2)), int(match.group(3) or 0)
    if minutes > 59:
        return None
    total = hours * 60 + minutes
    if total > MAX_OFFSET_MINUTES:
        return None
    return -total if match.group(1) == "-" else total


@lru_cache(maxsize=64)
def _zone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def zone_offset_minutes(zone_name: str, instant: datetime) -> int:
    """UTC offset (minutes) of an IANA zone at an instant; unknown zones count as UTC."""
    offset = instant.astimezone(_zone(zone_name or "UTC")).utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    return max(-MAX_OFFSET_MINUTES, min(MAX_OFFSET_MINUTES, minutes))


@dataclass(frozen=True)
class Placement:
    """Where an instant falls: the local day, the offset used and whether it was assumed."""

    day: date
    offset_minutes: int
    assumed: bool


def local_day(instant: datetime, offset_minutes: int) -> date:
    return (instant.astimezone(timezone.utc) + timedelta(minutes=offset_minutes)).date()


def place(instant: datetime, offset_text, home_zone: str) -> Placement:
    """Local day of ``instant`` under its recorded offset, or under the subject's home
    time zone (``assumed``) when the recorded offset is missing or invalid."""
    minutes = parse_offset(offset_text)
    if minutes is not None:
        return Placement(local_day(instant, minutes), minutes, False)
    minutes = zone_offset_minutes(home_zone, instant)
    return Placement(local_day(instant, minutes), minutes, True)


# ---- Keys -----------------------------------------------------------------------------------

def canonical(value) -> str:
    """Canonical JSON: sorted keys, compact separators, ASCII only, no NaN."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
                      default=_json_default)


def _json_default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"not serializable: {type(value).__name__}")


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def source_key(metric: str, **identity) -> str:
    """The series key used by every metric: sha256 of the canonical JSON of
    ``{"metric": metric, **identity}``. The method version is not part of the key, so keys
    (which appear in UI URLs) survive method bumps."""
    return digest({"metric": metric, **identity})


def is_source_key(value) -> bool:
    return isinstance(value, str) and bool(_SOURCE_KEY.fullmatch(value))


# ---- Units ----------------------------------------------------------------------------------

def unit_basis(unit, unit_status, canonical_unit: str, aliases: tuple[str, ...] = ()) -> str | None:
    """``source`` when the source confirmed the canonical unit, ``default`` when the unit is
    unverified (the canonical unit is assumed), None when a confirmed unit is another one
    (no conversion: such values are excluded)."""
    if unit_status == "confirmed":
        normalized = (unit or "").strip()
        return "source" if normalized == canonical_unit or normalized in aliases else None
    return "default"


# ---- Dates ----------------------------------------------------------------------------------

def check_day(value: date) -> date:
    if not MIN_DAY <= value <= MAX_DAY:
        raise ValueError(f"dates must lie between {MIN_DAY} and {MAX_DAY}")
    return value


def days(start: date, end: date):
    """Every day from ``start`` to ``end`` inclusive."""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def mean(values: list[Decimal]) -> Decimal:
    """Mean of decimals, rounded to two more decimal places than the most precise input,
    without trailing zeros beyond the inputs' precision (mean of 80.1 and 80.2 = 80.15)."""
    if not values:
        raise ValueError("mean of no values")
    places = max(max(-v.as_tuple().exponent, 0) for v in values)
    result = (sum(values, Decimal(0)) / len(values)).quantize(Decimal(1).scaleb(-(places + 2)))
    while -result.as_tuple().exponent > places and result == result.quantize(Decimal(1).scaleb(
            -(-result.as_tuple().exponent - 1))):
        result = result.quantize(Decimal(1).scaleb(-(-result.as_tuple().exponent - 1)))
    return result


def split_at_midnight(start: datetime, end: datetime, value: Decimal, offset_minutes: int) -> list[dict]:
    """Split an interval value at local midnight, proportionally to duration (wellbeing.md
    §3.3: an activity interval crossing midnight is split instead of dropped). Returns
    ``[{day, start_at, end_at, value, flags}]``; pieces carry ``split_at_midnight`` when a
    split happened. The parts add up to ``value`` exactly (the last piece takes the
    rounding remainder). For the activity importer (deferred) and its tests."""
    if end <= start:
        raise ValueError("end must follow start")
    shift = timedelta(minutes=offset_minutes)
    pieces, cursor = [], start
    while cursor < end:
        local = cursor.astimezone(timezone.utc) + shift
        next_midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(),
                                         timezone.utc) - shift
        piece_end = min(end, next_midnight)
        pieces.append([local.date(), cursor, piece_end])
        cursor = piece_end
    total = (end - start).total_seconds()
    places = max(-value.as_tuple().exponent, 0)
    quantum = Decimal(1).scaleb(-places)
    result, assigned = [], Decimal(0)
    for index, (day, piece_start, piece_end) in enumerate(pieces):
        if index == len(pieces) - 1:
            share = value - assigned
        else:
            share = (value * Decimal((piece_end - piece_start).total_seconds()) / Decimal(total)).quantize(quantum)
            assigned += share
        result.append({"day": day, "start_at": piece_start, "end_at": piece_end, "value": share,
                       "flags": ["split_at_midnight"] if len(pieces) > 1 else []})
    return result
