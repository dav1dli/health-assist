"""Assay mapping write path (docs/spec/clinical-stats.md §3).

A person maps the lab lines of accepted intake documents, grouped by their exact context
(test name, unit, specimen, method, laboratory, reference text), to a canonical metric. Each
context becomes one approved mapping (``assay.create_mapping``) applied to every matching line
of the subject (``assay.apply_mapping``), bound to the line's fingerprint
(``clinical.result_fingerprint``, the encoding the read path verifies). Accepting a later
intake document applies the active mappings to its new lines (``apply_for_document``).
Imported observation metric keys are linked to canonical metrics (``assay.link_metric``).

Reads use ``health_web_read``; writes ``health_web_write`` through the SQL functions of
011_assay_write.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid

import psycopg
from psycopg.types.json import Jsonb

from . import clinical

CONTEXT_FIELDS = ("alias", "unit", "specimen", "method", "laboratory", "reference_text")
LINE_FIELDS = ("test_name", "unit", "specimen", "method", "laboratory", "reference_text")
METRIC = re.compile(r"^[a-z][a-z0-9_.]*$")
REASON_DEFAULT = "Mapped in Clinical stats by the person reviewing their lab results."


class MappingError(Exception):
    code = "mapping_refused"


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def context_of(line: dict) -> dict:
    """The mapping context of a lab line (all six fields; null stays null)."""
    return {"alias": line["test_name"], **{field: line.get(field) for field in CONTEXT_FIELDS[1:]}}


def _context_key(context: dict) -> tuple:
    return tuple(context.get(field) for field in CONTEXT_FIELDS)


_LINES = """
SELECT r.id, r.document_id, r.test_name, r.unit, r.specimen, r.method, r.laboratory, r.reference_text,
       r.result_text, r.collection_date, a.payload->>'document_date' AS document_date, d.filename,
       EXISTS (SELECT 1 FROM assay.active_applications x WHERE x.result_id = r.id) AS mapped
  FROM health.intake_laboratory_results r
  JOIN health.accepted_intakes a ON a.document_id = r.document_id AND a.subject_key = r.subject_key
  JOIN intake.documents d ON d.id = r.document_id
 WHERE r.subject_key = %(subject)s
   AND NOT EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = r.document_id)
"""

_ACTIVE_VERSIONS = """
SELECT v.mapping_id, v.version, v.payload, v.proposal_sha256, d.reviewer, d.decided_at
  FROM assay.mapping_versions v
  JOIN assay.mapping_decisions d ON d.mapping_id = v.mapping_id AND d.version = v.version AND d.decision = 'approve'
 WHERE NOT EXISTS (SELECT 1 FROM assay.mapping_revocations r WHERE r.mapping_id = v.mapping_id AND r.version = v.version)
"""


def _active_versions(conn) -> list[dict]:
    return conn.execute(_ACTIVE_VERSIONS).fetchall()


def overview(conn: psycopg.Connection, subject_key: str, panel_keys: tuple[str, ...]) -> dict:
    """What the mapping step shows: unmapped line groups, imported metric keys without a link,
    the active mappings with their applied counts, and the active links."""
    lines = conn.execute(_LINES, {"subject": subject_key}).fetchall()
    versions = _active_versions(conn)
    by_context = {}
    for version in versions:
        context = version["payload"].get("context") if isinstance(version["payload"], dict) else None
        if isinstance(context, dict):
            by_context.setdefault(_context_key(context), []).append(version)
    groups: dict[tuple, dict] = {}
    applied: dict[str, int] = {}
    for line in lines:
        key = _context_key(context_of(line))
        if line["mapped"]:
            for version in by_context.get(key, []):
                applied[str(version["mapping_id"])] = applied.get(str(version["mapping_id"]), 0) + 1
            continue
        day = line["collection_date"].isoformat() if line["collection_date"] else line["document_date"]
        group = groups.setdefault(key, {"context": context_of(line), "count": 0, "first_date": None,
                                        "last_date": None, "examples": [],
                                        "existing": [{"mapping_id": str(v["mapping_id"]), "version": v["version"],
                                                      "canonical_metric": v["payload"].get("canonical_metric")}
                                                     for v in by_context.get(key, [])]})
        group["count"] += 1
        if day:
            group["first_date"] = min(filter(None, (group["first_date"], day)))
            group["last_date"] = max(filter(None, (group["last_date"], day)))
        if len(group["examples"]) < 3:
            group["examples"].append({"result_text": line["result_text"], "date": day, "filename": line["filename"],
                                      "document_id": str(line["document_id"])})
    observation_metrics = conn.execute(
        """SELECT o.metric, array_agg(DISTINCT coalesce(o.unit, '')) AS units, count(*) AS count,
                  min(o.collection_date) AS first_date, max(o.collection_date) AS last_date
             FROM health.observations o
            WHERE o.subject_key = %(subject)s AND o.evidence_domain = 'clinical' AND o.is_preferred
              AND o.metric <> ALL(%(panel)s)
              AND NOT EXISTS (SELECT 1 FROM assay.metric_links l WHERE l.observation_metric = o.metric
                                 AND l.revoked_at IS NULL)
            GROUP BY o.metric ORDER BY o.metric""", {"subject": subject_key, "panel": list(panel_keys)}).fetchall()
    links = conn.execute("SELECT id, observation_metric, canonical_metric, created_by, created_at FROM assay.metric_links "
                         "WHERE revoked_at IS NULL ORDER BY observation_metric").fetchall()
    mappings = [{"mapping_id": str(v["mapping_id"]), "version": v["version"],
                 "canonical_metric": v["payload"].get("canonical_metric"), "context": v["payload"].get("context"),
                 "reviewer": v["reviewer"], "decided_at": v["decided_at"],
                 "applied_count": applied.get(str(v["mapping_id"]), 0)} for v in versions]
    return {"unmapped": sorted(groups.values(), key=lambda g: (str(g["context"]["alias"]).lower(), -g["count"])),
            "observation_metrics": observation_metrics, "mappings": mappings, "links": links}


def _call(conn, query, params):
    try:
        with conn.transaction():
            return conn.execute(query, params).fetchall()
    except psycopg.Error as exc:
        if exc.sqlstate in ("22023", "23505"):
            message = getattr(exc.diag, "message_primary", None) or type(exc).__name__
            raise MappingError(message[:300]) from None
        raise


def _matching_lines(conn, subject_key: str, context: dict) -> list[dict]:
    """Accepted, undeleted lines of the subject with exactly this context, fingerprint-ready."""
    rows = conn.execute(_LINES, {"subject": subject_key}).fetchall()
    ids = [row["id"] for row in rows if _context_key(context_of(row)) == _context_key(context)]
    full = clinical._intake_results(conn, subject_key, ids)
    return [full[i] for i in ids if i in full]


def _apply(conn, subject_key: str, line: dict, mapping_id, version: int, reason: str, actor: str) -> None:
    _call(conn, "SELECT assay.apply_mapping(%s, %s, %s, %s, %s, %s, %s, %s)",
          (uuid.uuid4(), subject_key, line["id"], mapping_id, version, clinical.result_fingerprint(line), reason, actor))


def create_mappings(conn: psycopg.Connection, subject_key: str, contexts: list[dict], canonical_metric: str,
                    reason: str, actor: str) -> dict:
    """Map each context to ``canonical_metric`` (reusing an active mapping with the same
    context and metric) and apply it to every matching line of the subject."""
    if not METRIC.match(canonical_metric or "") or len(canonical_metric) > 200:
        raise MappingError("the metric is a lower-case dotted key, e.g. lab.hba1c")
    reason = (reason or REASON_DEFAULT).strip()
    if not contexts:
        raise MappingError("choose at least one lab name")
    versions = _active_versions(conn)
    mapped, applied = 0, 0
    for raw in contexts:
        if not isinstance(raw, dict) or set(raw) - set(CONTEXT_FIELDS) or "alias" not in raw:
            raise MappingError("a context names alias, unit, specimen, method, laboratory and reference_text")
        context = {field: raw.get(field) for field in CONTEXT_FIELDS}
        lines = _matching_lines(conn, subject_key, context)
        if not lines:
            raise MappingError(f"no accepted lab line named {context['alias']!r} with that unit and context")
        existing = next((v for v in versions if v["payload"].get("context") == context
                         and v["payload"].get("canonical_metric") == canonical_metric), None)
        if existing:
            mapping_id, version = existing["mapping_id"], existing["version"]
        else:
            evidence = lines[0]
            payload = {"canonical_metric": canonical_metric, "context": context,
                       "evidence_result_sha256": clinical.result_fingerprint(evidence), "created_in": "web"}
            proposal = hashlib.sha256(_canonical(payload).encode()).hexdigest()
            mapping_id, version = uuid.uuid4(), 1
            _call(conn, "SELECT assay.create_mapping(%s, %s, %s, %s, %s, %s, %s)",
                  (mapping_id, subject_key, Jsonb(payload), proposal, evidence["id"], reason, actor))
            mapped += 1
        for line in lines:
            _apply(conn, subject_key, line, mapping_id, version, reason, actor)
            applied += 1
    return {"canonical_metric": canonical_metric, "mappings_created": mapped, "lines_applied": applied}


def apply_for_document(conn: psycopg.Connection, subject_key: str, document_id, actor: str) -> int:
    """After an intake document is accepted: apply the active mappings that match its lines."""
    versions = _active_versions(conn)
    if not versions:
        return 0
    rows = conn.execute("SELECT id FROM health.intake_laboratory_results WHERE document_id = %s AND subject_key = %s",
                        (document_id, subject_key)).fetchall()
    lines = clinical._intake_results(conn, subject_key, [row["id"] for row in rows])
    count = 0
    for line in lines.values():
        for version in versions:
            context = version["payload"].get("context")
            if isinstance(context, dict) and clinical._context_matches(context, line):
                _apply(conn, subject_key, line, version["mapping_id"], version["version"],
                       "Applied on acceptance: the line matches an approved mapping.", actor)
                count += 1
    return count


def revoke_mapping(conn: psycopg.Connection, mapping_id: uuid.UUID, version: int, reason: str, actor: str) -> dict:
    _call(conn, "SELECT assay.revoke_mapping(%s, %s, %s, %s)", (mapping_id, version, reason, actor))
    return {"mapping_id": str(mapping_id), "version": version, "revoked": True}


def link_metric(conn: psycopg.Connection, observation_metric: str, canonical_metric: str, reason: str,
                actor: str) -> dict:
    for key in (observation_metric, canonical_metric):
        if not METRIC.match(key or "") or len(key) > 200:
            raise MappingError("metrics are lower-case dotted keys")
    row = _call(conn, "SELECT * FROM assay.link_metric(%s, %s, %s, %s)",
                (observation_metric, canonical_metric, (reason or REASON_DEFAULT).strip(), actor))[0]
    return {"id": row["id"], "observation_metric": row["observation_metric"], "canonical_metric": row["canonical_metric"]}


def unlink_metric(conn: psycopg.Connection, link_id: int, reason: str, actor: str) -> dict:
    done = _call(conn, "SELECT assay.unlink_metric(%s, %s, %s) AS done", (link_id, reason, actor))[0]["done"]
    return {"id": link_id, "revoked": bool(done)}
