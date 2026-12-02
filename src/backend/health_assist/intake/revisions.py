"""Revision history of an upload (docs/spec/intake.md §6.5): who wrote each revision, the
request (note and answers) it answers, and what changed against the revision before it —
fields, lines and open questions. Computed from the stored proposals; nothing is stored.
Reads use ``health_web_read``; payload content is returned only as changed values.
"""

from __future__ import annotations

import json
import uuid

import psycopg

from . import model
from .store import answers_of

LINES_MAX = 100
VALUE_MAX = 300

# Lines of a section and the fields that name a line (pairs lines across revisions).
SECTIONS = (
    ("laboratories", "Lab", ("test_name", "collection_date")),
    ("medications", "Medication", ("drug_name", "strength")),
    ("pharmacy_items", "Pharmacy item", ("product_name",)),
)
TOP_FIELDS = ("document_type", "title", "document_date", "summary")
PHARMACY_FIELDS = ("sale_date", "pharmacy_name", "total_price", "currency", "currency_source", "source_text")


def _text(value) -> str | None:
    if value is None or value == "" or value == []:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= VALUE_MAX else text[:VALUE_MAX - 1] + "…"


def _lines(payload: dict, section: str) -> list[dict]:
    if section == "pharmacy_items":
        pharmacy = payload.get("pharmacy") if isinstance(payload.get("pharmacy"), dict) else None
        items = pharmacy.get("items") if pharmacy else None
    else:
        items = payload.get(section)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _label(line: dict, keys: tuple[str, ...]) -> str:
    return " · ".join(str(line[key]) for key in keys if line.get(key)) or "(unnamed)"


def _field_changes(before: dict, after: dict, fields=None) -> list[dict]:
    names = fields or sorted(set(before) | set(after))
    changes = []
    for name in names:
        old, new = _text(before.get(name)), _text(after.get(name))
        if old != new:
            changes.append({"field": name, "before": old, "after": new})
    return changes


def diff(before: dict | None, after: dict) -> dict:
    """What changed from ``before`` (None: the first revision) to ``after``."""
    before = before or {}
    fields = _field_changes(before, after, TOP_FIELDS)
    old_name = (before.get("patient_name") or {}).get("name") if isinstance(before.get("patient_name"), dict) else None
    new_name = (after.get("patient_name") or {}).get("name") if isinstance(after.get("patient_name"), dict) else None
    if old_name != new_name:
        fields.append({"field": "patient_name", "before": _text(old_name), "after": _text(new_name)})
    old_pharmacy = before.get("pharmacy") if isinstance(before.get("pharmacy"), dict) else {}
    new_pharmacy = after.get("pharmacy") if isinstance(after.get("pharmacy"), dict) else {}
    fields += [{**change, "field": f"pharmacy.{change['field']}"}
               for change in _field_changes(old_pharmacy, new_pharmacy, PHARMACY_FIELDS)]

    lines, counts = [], {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for section, title, keys in SECTIONS:
        old_lines, new_lines = _lines(before, section), _lines(after, section)
        remaining = list(old_lines)
        for line in new_lines:
            match = next((old for old in remaining if old == line), None)
            if match is None:
                key = tuple(line.get(k) for k in keys)
                match = next((old for old in remaining if tuple(old.get(k) for k in keys) == key), None)
            if match is None:
                counts["added"] += 1
                lines.append({"section": title, "label": _label(line, keys), "change": "added", "fields": []})
                continue
            remaining.remove(match)
            if match == line:
                counts["unchanged"] += 1
                continue
            counts["changed"] += 1
            lines.append({"section": title, "label": _label(line, keys), "change": "changed",
                          "fields": _field_changes(match, line)})
        for line in remaining:
            counts["removed"] += 1
            lines.append({"section": title, "label": _label(line, keys), "change": "removed", "fields": []})

    old_questions = [q for q in before.get("clarifications") or [] if isinstance(q, str)]
    new_questions = [q for q in after.get("clarifications") or [] if isinstance(q, str)]
    return {"fields": fields, "lines": lines[:LINES_MAX], "lines_truncated": len(lines) > LINES_MAX, "counts": counts,
            "questions": {"resolved": [q for q in old_questions if q not in new_questions],
                          "added": [q for q in new_questions if q not in old_questions],
                          "kept": [q for q in new_questions if q in old_questions]}}


def history(conn: psycopg.Connection, upload_id: uuid.UUID) -> list[dict]:
    """Every revision, newest first: ``{revision, sha256, created_at, author, actor, request,
    changes}``. ``request`` is the draft request the revision answers (note, answers with
    their outcome: ``resolved`` when the question is gone, else ``still_open``)."""
    proposals = conn.execute("SELECT revision, sha256, payload, created_at FROM intake.proposals WHERE document_id = %s "
                             "ORDER BY revision", (upload_id,)).fetchall()
    actors = {row["revision"]: row["actor"] for row in conn.execute(
        "SELECT revision, actor FROM intake.events WHERE document_id = %s AND event = 'proposed' ORDER BY id",
        (upload_id,)).fetchall()}
    requests = {row["result_revision"]: row for row in conn.execute(
        "SELECT id, base_revision, note, requested_by, channel, created_at, result_revision FROM intake.draft_requests "
        "WHERE document_id = %s AND result_revision IS NOT NULL", (upload_id,)).fetchall()}
    answers = answers_of(conn, [row["id"] for row in requests.values()])
    out, previous = [], None
    for row in proposals:
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        open_now = [q for q in payload.get("clarifications") or [] if isinstance(q, str)]
        request = requests.get(row["revision"])
        out.append({
            "revision": row["revision"], "sha256": row["sha256"], "created_at": row["created_at"],
            "author": payload.get("extraction_model"), "actor": actors.get(row["revision"]),
            "request": None if request is None else {
                "id": str(request["id"]), "base_revision": request["base_revision"], "note": request["note"],
                "requested_by": request["requested_by"], "channel": request["channel"],
                "created_at": request["created_at"],
                "answers": [{**item, "outcome": "still_open" if item["question"] in open_now else "resolved"}
                            for item in answers.get(str(request["id"]), [])]},
            "changes": diff(previous, payload) if previous is not None else None,
        })
        previous = payload
    out.reverse()
    return out


def revision(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, number: int) -> dict:
    """One stored revision with its hash check (for viewing an earlier revision)."""
    from .view import UploadNotFound

    row = conn.execute("SELECT revision, sha256, payload, created_at FROM intake.proposals "
                       "WHERE document_id = %s AND subject_key = %s AND revision = %s",
                       (upload_id, subject_key, number)).fetchone()
    if row is None:
        raise UploadNotFound("revision not found")
    return {**row, "hash_verified": model.stored_hash_matches(row["payload"], row["sha256"])}
