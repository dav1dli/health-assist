"""Reading categories for adults: blood pressure (AHA) and BMI (CDC). Never diagnoses.

Blood pressure: ONE threshold table (``BP_THRESHOLDS``) drives both ``classify`` and the
chart bands (``bp_bands``), so the two cannot disagree. Legacy defect fixed: the legacy
bands started "Severe" at 180/120 while the classifier used >180/>120; here a reading of
exactly 180/120 is Stage 2 in both (AHA: hypertensive crisis is *higher than* 180 and/or
*higher than* 120).

BMI is computed at read time from the day's weight and the height in effect that day; the
adult category needs an age of at least 20 on that day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

BP_POLICY = "aha-adult-2025-08-14-low-indicator-v2"
BP_REFERENCE = "https://www.heart.org/en/health-topics/high-blood-pressure/understanding-blood-pressure-readings"
BP_NOTE = "Adult reading category for orientation; not a diagnosis."
BP_MIN_AGE = 18


@dataclass(frozen=True)
class Threshold:
    """A category applies when systolic or diastolic reaches its bound (``>=``), or exceeds
    it when ``strict`` (``>``). ``None`` means the component does not decide."""

    category: str
    systolic: int | None
    diastolic: int | None
    strict: bool = False

    def matches(self, systolic: Decimal, diastolic: Decimal) -> bool:
        def hit(value, bound):
            return bound is not None and (value > bound if self.strict else value >= bound)
        return hit(systolic, self.systolic) or hit(diastolic, self.diastolic)


# Checked top-down; the first match wins, else "Normal".
BP_THRESHOLDS = (
    Threshold("Severe", 180, 120, strict=True),
    Threshold("Stage 2", 140, 90),
    Threshold("Stage 1", 130, 80),
    Threshold("Elevated", 120, None),
)
BP_NORMAL = "Normal"
# Separate low indicator: systolic < 90 or diastolic < 60.
BP_LOW = {"systolic": 90, "diastolic": 60}


def age_on(birth: date | None, day: date) -> int | None:
    if birth is None or birth > day:
        return None
    return day.year - birth.year - ((day.month, day.day) < (birth.month, birth.day))


def classify_bp(systolic, diastolic, birth: date | None, day: date) -> dict:
    """``{category, low, unavailable}``; category None (with a reason) without a birth date
    or below age 18."""
    age = age_on(birth, day)
    if birth is None:
        return {"category": None, "low": None, "unavailable": "birth_date_required"}
    if age is None or age < BP_MIN_AGE:
        return {"category": None, "low": None, "unavailable": "below_adult_age"}
    systolic, diastolic = Decimal(str(systolic)), Decimal(str(diastolic))
    category = next((t.category for t in BP_THRESHOLDS if t.matches(systolic, diastolic)), BP_NORMAL)
    low = systolic < BP_LOW["systolic"] or diastolic < BP_LOW["diastolic"]
    return {"category": category, "low": low, "unavailable": None}


def bp_bands() -> dict:
    """Chart bands per component derived from ``BP_THRESHOLDS``: ``[{category, lower,
    lower_inclusive, upper, upper_inclusive}]`` from Low up to the open-ended top band."""
    bands = {}
    for component in ("systolic", "diastolic"):
        edges = sorted({(getattr(t, component), t.strict, t.category) for t in BP_THRESHOLDS
                        if getattr(t, component) is not None})
        rows = [{"category": "Low", "lower": 0, "lower_inclusive": False, "upper": BP_LOW[component],
                 "upper_inclusive": False}]
        lower, lower_inclusive, category = BP_LOW[component], True, BP_NORMAL
        for bound, strict, name in edges:
            rows.append({"category": category, "lower": lower, "lower_inclusive": lower_inclusive,
                         "upper": bound, "upper_inclusive": strict})
            lower, lower_inclusive, category = bound, not strict, name
        rows.append({"category": category, "lower": lower, "lower_inclusive": lower_inclusive, "upper": None,
                     "upper_inclusive": False})
        bands[component] = rows
    return bands


def bp_reference() -> dict:
    return {"policy": BP_POLICY, "reference": BP_REFERENCE, "note": BP_NOTE, "minimum_age": BP_MIN_AGE,
            "thresholds": [{"category": t.category, "systolic": t.systolic, "diastolic": t.diastolic,
                            "comparison": ">" if t.strict else ">="} for t in BP_THRESHOLDS],
            "low": {**BP_LOW, "comparison": "<"}, "bands": bp_bands()}


# ---- BMI ------------------------------------------------------------------------------------

BMI_REFERENCE = "CDC adult BMI categories (2024); screening measure, not a diagnosis"
BMI_MIN_AGE = 20
BMI_CATEGORIES = ((Decimal("18.5"), "Underweight"), (Decimal("25"), "Healthy weight"), (Decimal("30"), "Overweight"))
BMI_TOP = "Obesity"


def bmi(weight_kg, height_cm) -> Decimal | None:
    """kg / m², one decimal (half up); None without a positive height."""
    if weight_kg is None or height_cm is None:
        return None
    weight, height = Decimal(str(weight_kg)), Decimal(str(height_cm))
    if weight <= 0 or height <= 0:
        return None
    return (weight / (height / 100) ** 2).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def bmi_category(weight_kg, height_cm, birth: date | None, day: date) -> str | None:
    """CDC adult category from the unrounded BMI; None below age 20 or without a birth date."""
    age = age_on(birth, day)
    if age is None or age < BMI_MIN_AGE or weight_kg is None or height_cm is None:
        return None
    height_squared = (Decimal(str(height_cm)) / 100) ** 2
    if height_squared <= 0:
        return None
    weight = Decimal(str(weight_kg))
    for threshold, category in BMI_CATEGORIES:
        if weight < threshold * height_squared:
            return category
    return BMI_TOP
