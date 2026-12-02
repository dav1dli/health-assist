"""Clinical stats: the metabolic panel series (docs/spec/clinical-stats.md §4, §6).

Per panel metric, every value from every report combined:

| Source | Joins when | Read as |
|---|---|---|
| Imported observation (`reviewed_document`) | its metric is the panel key or a key linked to it (``assay.metric_links``) | ``value_num`` with its qualifier; preferred rows, measured origins, quality ``valid``, unit ``confirmed`` |
| Accepted intake lab line (`intake_document`) | an active, verified assay mapping to the panel key (``clinical.assay_history``) | its text, read strictly: ``4,2`` / ``4.2`` / ``< 0.5``; anything else is not a number |

A value is drawn when its unit is one the metric accepts (converted to the display unit,
marked ``converted``) and it has a date (the line's collection date, else the accepted
document's date). Values with a qualifier other than ``=`` are kept as limits. The same metric,
day and displayed value from two sources is one point with both sources. Everything left out is
counted by reason. Categories come from clinical_reference.py.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import psycopg

from . import clinical
from .clinical_reference import (BY_KEY, METS, METS_CRITERIA, METS_WAIST, PANEL, Metric, classify, normalize_unit,
                                 reference, to_display)

MEASURED = ("clinical", "device", "manual")
_NUMBER = re.compile(r"^\s*(<=|>=|<|>|≤|≥)?\s*([0-9]+(?:[.,][0-9]+)?)\s*$")
_QUALIFIERS = {"≤": "<=", "≥": ">="}


def parse_result(text: str | None) -> tuple[str, Decimal] | None:
    """``(qualifier, value)`` for a plain number with an optional comparison, else None."""
    match = _NUMBER.match(text or "")
    if not match:
        return None
    try:
        value = Decimal(match.group(2).replace(",", "."))
    except InvalidOperation:
        return None
    qualifier = match.group(1) or "="
    return _QUALIFIERS.get(qualifier, qualifier), value


def _round(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def subject_sex(conn, subject_key: str) -> str | None:
    """The profile's biological sex (``female``/``male``), if recorded (``profile.attributes``,
    added with the profile change of stage 3; None before)."""
    if not conn.execute("SELECT to_regclass('profile.attributes') IS NOT NULL AS present").fetchone()["present"]:
        return None
    row = conn.execute("SELECT value FROM profile.attributes WHERE subject_key = %s AND kind = 'sex' "
                       "ORDER BY revision DESC LIMIT 1", (subject_key,)).fetchone()
    return row["value"] if row and row["value"] in ("female", "male") else None


def _observation_keys(conn, panel_key: str) -> list[str]:
    rows = conn.execute("SELECT observation_metric FROM assay.metric_links WHERE canonical_metric = %s "
                        "AND revoked_at IS NULL", (panel_key,)).fetchall()
    return [panel_key, *[row["observation_metric"] for row in rows]]


def _observations(conn, subject_key: str, keys: list[str]) -> list[dict]:
    rows = conn.execute(
        """SELECT o.id, o.metric, o.value_num, o.value_text, o.qualifier, o.unit, o.unit_status, o.origin,
                  o.quality_status, o.collection_date,
                  (SELECT sf.path FROM health.observation_sources os
                     JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                     JOIN health.source_files sf ON sf.id = sr.source_file_id AND sf.subject_key = sr.subject_key
                    WHERE os.observation_id = o.id ORDER BY sf.path LIMIT 1) AS source_path,
                  (SELECT d.id FROM health.observation_sources os
                     JOIN health.source_records sr ON sr.id = os.record_id AND sr.subject_key = os.subject_key
                     JOIN health.documents d ON d.source_file_id = sr.source_file_id AND d.subject_key = sr.subject_key
                    WHERE os.observation_id = o.id ORDER BY d.id LIMIT 1) AS document_id
             FROM health.observations o
            WHERE o.subject_key = %s AND o.evidence_domain = 'clinical' AND o.metric = ANY(%s) AND o.is_preferred
            ORDER BY o.collection_date NULLS LAST, o.id""", (subject_key, keys)).fetchall()
    return rows


def _intake_lines(conn, subject_key: str, panel_key: str) -> list[dict]:
    lines = clinical.assay_history(conn, subject_key, panel_key, limit=clinical.ASSAY_LIMIT_MAX)
    if not lines:
        return []
    documents = {row["document_id"]: row for row in conn.execute(
        """SELECT a.document_id, a.payload->>'document_date' AS document_date, d.id AS filed_document_id, u.filename
             FROM health.accepted_intakes a
             JOIN health.documents d ON d.source_file_id = a.source_file_id AND d.subject_key = a.subject_key
             JOIN intake.documents u ON u.id = a.document_id
            WHERE a.subject_key = %s AND a.document_id = ANY(%s::uuid[])""",
        (subject_key, sorted({line["document_id"] for line in lines}))).fetchall()}
    for line in lines:
        info = documents.get(next((key for key in documents if str(key) == line["document_id"]), None), {})
        line["document_date"] = info.get("document_date")
        line["filed_document_id"] = info.get("filed_document_id")
        line["filename"] = info.get("filename")
    return lines


def _day(value) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def series(conn: psycopg.Connection, subject_key: str, metric: Metric, sex: str | None) -> dict:
    """The combined, classified values of one panel metric, oldest first."""
    excluded: dict[str, int] = {}
    points: dict[tuple, dict] = {}

    def skip(reason: str) -> None:
        excluded[reason] = excluded.get(reason, 0) + 1

    def add(day, qualifier, value, unit, source: dict) -> None:
        if day is None:
            return skip("no date")
        shown, normalized = to_display(metric, value, unit)
        if shown is None:
            return skip(f"unit not accepted ({unit or 'none'})")
        shown = _round(shown, metric.decimals)
        band = classify(metric, value, unit, sex) if qualifier == "=" else None
        key = (day, qualifier, shown)
        point = points.get(key)
        if point is None:
            point = points[key] = {
                "date": day.isoformat(), "qualifier": qualifier, "value": str(shown),
                "original": {"value": str(value), "unit": unit},
                "converted": normalized != normalize_unit(metric.display_unit),
                "category": band.category if band else None, "category_label": band.label if band else None,
                "tone": band.tone if band else None, "sources": []}
        point["sources"].append(source)

    for row in _observations(conn, subject_key, _observation_keys(conn, metric.key)):
        if row["origin"] not in MEASURED:
            skip(f"origin {row['origin']}")
        elif row["quality_status"] != "valid" or row["unit_status"] != "confirmed":
            skip("unverified unit or quality")
        elif row["value_num"] is None:
            skip("not a number")
        else:
            add(row["collection_date"], row["qualifier"], Decimal(row["value_num"]), row["unit"], {
                "kind": "reviewed_document", "metric": row["metric"], "observation_id": row["id"],
                "path": row["source_path"], "document_id": row["document_id"]})
    for line in _intake_lines(conn, subject_key, metric.key):
        parsed = parse_result(line["result_text"])
        if parsed is None:
            skip("result text is not a plain number")
            continue
        qualifier, value = parsed
        add(_day(line["collection_date"]) or _day(line["document_date"]), qualifier, value, line["unit"], {
            "kind": "intake_document", "result_id": line["id"], "test_name": line["test_name"],
            "result_text": line["result_text"], "filename": line.get("filename"),
            "document_id": line.get("filed_document_id"), "upload_id": line["document_id"]})
    ordered = [points[key] for key in sorted(points, key=lambda k: (k[0], k[2]))]
    exact = [p for p in ordered if p["qualifier"] == "="]
    return {**reference(metric), "points": ordered, "latest": exact[-1] if exact else None,
            "excluded": [{"reason": reason, "count": count} for reason, count in sorted(excluded.items())],
            "sex": sex}


def _sex_rule(value: Decimal, men: Decimal, women: Decimal, sex: str | None, below: bool) -> bool | None:
    """Whether a sex-specific cut-point is met; None when the sex is unknown and the value lies
    between the two cut-points."""
    if sex in ("male", "female"):
        cut = men if sex == "male" else women
        return value < cut if below else value >= cut
    if below:  # e.g. HDL: < 40 (men) / < 50 (women)
        return True if value < men else False if value >= women else None
    return True if value >= men else False if value < women else None  # e.g. waist: >= 94 / >= 80


def metabolic_syndrome(conn, subject_key: str, sex: str | None, metrics: dict[str, dict]) -> dict:
    """The five harmonized criteria (Alberti 2009) with the latest value of each: met, not met
    or undetermined (no value, or the sex is needed). A count of criteria, not a diagnosis."""
    from .wellbeing import blood_pressure

    def latest(key):
        point = metrics[key]["latest"]
        return (Decimal(point["value"]), point["date"]) if point else None

    rules = {key: rule for key, _, rule in METS_CRITERIA}
    labels = {key: label for key, label, _ in METS_CRITERIA}
    found: dict[str, dict] = {}
    waist = conn.execute(
        "SELECT value_num, collection_date FROM health.observations WHERE subject_key = %s AND is_preferred "
        "AND metric = 'body_composition.waist_circumference' AND quality_status = 'valid' "
        "ORDER BY collection_date DESC NULLS LAST, id DESC LIMIT 1", (subject_key,)).fetchone()
    if waist and waist["value_num"] is not None:
        found["waist"] = {"value": str(waist["value_num"]), "unit": "cm", "date": waist["collection_date"].isoformat(),
                          "met": _sex_rule(Decimal(waist["value_num"]), METS_WAIST["male"], METS_WAIST["female"], sex, False)}
    if (tg := latest("lab.triglycerides")):
        found["triglycerides"] = {"value": str(tg[0]), "unit": "mg/dL", "date": tg[1], "met": tg[0] >= 150}
    if (hdl := latest("lab.cholesterol_hdl")):
        found["hdl"] = {"value": str(hdl[0]), "unit": "mg/dL", "date": hdl[1],
                        "met": _sex_rule(hdl[0], Decimal(40), Decimal(50), sex, True)}
    if (bp := blood_pressure.latest(conn, subject_key)):
        found["blood_pressure"] = {"value": f"{bp['systolic']}/{bp['diastolic']}", "unit": "mmHg",
                                   "date": bp["date"].isoformat() if hasattr(bp["date"], "isoformat") else bp["date"],
                                   "met": Decimal(str(bp["systolic"])) >= 130 or Decimal(str(bp["diastolic"])) >= 85}
    if (glucose := latest("lab.glucose_fasting")):
        found["glucose"] = {"value": str(glucose[0]), "unit": "mg/dL", "date": glucose[1], "met": glucose[0] >= 100}
    criteria = [{"key": key, "label": labels[key], "rule": rules[key], **found.get(key, {"value": None, "unit": None,
                                                                                         "date": None, "met": None})}
                for key, _, _ in METS_CRITERIA]
    return {"criteria": criteria, "met": sum(c["met"] is True for c in criteria),
            "known": sum(c["met"] is not None for c in criteria), "threshold": 3,
            "source": {"name": METS.name, "detail": METS.detail, "url": METS.url},
            "note": "A count of criteria from the latest value of each, possibly from different dates; drug treatment for "
                    "any of them also counts and is not taken into account here. Not a diagnosis."}


def panel(conn: psycopg.Connection, subject_key: str) -> dict:
    """Every panel metric's series (metrics without values included, empty) and the metabolic
    syndrome criteria."""
    clinical._begin_read(conn)
    sex = subject_sex(conn, subject_key)
    metrics = [series(conn, subject_key, metric, sex) for metric in PANEL]
    return {"sex": sex, "metrics": metrics,
            "metabolic_syndrome": metabolic_syndrome(conn, subject_key, sex, {m["key"]: m for m in metrics}),
            "disclaimer": "Classification thresholds from the cited sources; not a diagnosis. A single value does not "
                          "establish a condition."}


def one(conn: psycopg.Connection, subject_key: str, key: str) -> dict:
    metric = BY_KEY.get(key)
    if metric is None:
        raise ValueError("not a panel metric")
    clinical._begin_read(conn)
    return series(conn, subject_key, metric, subject_sex(conn, subject_key))
