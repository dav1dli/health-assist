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
from .clinical_reference import (BY_KEY, URINE_METRICS, URINE_WORDS, name_rule, normalize_name, normalize_unit,
                                 unit_fits)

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


def overview(conn: psycopg.Connection, subject_key: str, panel_keys: tuple[str, ...], document_id=None) -> dict:
    """What the mapping step shows: unmapped line groups (each with the automatic rules'
    ``status``, ``suggested`` metric and ``hint``), imported metric keys without a link, the
    active mappings with their applied counts, and the active links. ``needs_decision`` counts
    the unmapped lines a person has to look at (status ``needs_decision`` or ``assign``, the
    latter for lines accepted before the rules ran). With ``document_id`` only that document's
    unmapped lines are grouped."""
    lines = conn.execute(_LINES, {"subject": subject_key}).fetchall()
    rules = _Rules(conn)
    versions = rules.versions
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
        if document_id is not None and str(line["document_id"]) != str(document_id):
            continue
        day = line["collection_date"].isoformat() if line["collection_date"] else line["document_date"]
        group = groups.setdefault(key, {"context": context_of(line), "count": 0, "first_date": None,
                                        "last_date": None, "examples": [],
                                        "existing": [{"mapping_id": str(v["mapping_id"]), "version": v["version"],
                                                      "canonical_metric": v["payload"].get("canonical_metric")}
                                                     for v in by_context.get(key, [])]})
        if "status" not in group:
            decision = rules.decide(group["context"])
            group.update(status=decision["status"], suggested=decision["metric"], hint=decision["hint"])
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
                 "created_in": v["payload"].get("created_in"), "basis": v["payload"].get("basis"),
                 "applied_count": applied.get(str(v["mapping_id"]), 0)} for v in versions]
    unmapped = sorted(groups.values(), key=lambda g: (str(g["context"]["alias"]).lower(), -g["count"]))
    return {"unmapped": unmapped,
            "needs_decision": sum(g["count"] for g in unmapped if g["status"] in ("needs_decision", "assign")),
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


def apply_for_document(conn: psycopg.Connection, subject_key: str, document_id, actor: str) -> dict:
    """After an intake document is accepted: apply the active mappings that match its lines
    exactly, then the automatic rules to the rest. ``{lines_mapped, auto_assigned,
    needs_decision, unmapped}`` (``lines_mapped`` counts both)."""
    rules = _Rules(conn)
    rows = conn.execute("SELECT id FROM health.intake_laboratory_results WHERE document_id = %s AND subject_key = %s",
                        (document_id, subject_key)).fetchall()
    lines = clinical._intake_results(conn, subject_key, [row["id"] for row in rows])
    exact = 0
    for line in lines.values():
        for version in rules.versions:
            context = version["payload"].get("context")
            if isinstance(context, dict) and clinical._context_matches(context, line):
                _apply(conn, subject_key, line, version["mapping_id"], version["version"],
                       "Applied on acceptance: the line matches an approved mapping.", actor)
                exact += 1
    auto = _auto_assign(conn, subject_key, _unmapped_lines(conn, subject_key, document_id), actor, rules)
    unmapped = len(_unmapped_lines(conn, subject_key, document_id))
    return {"lines_mapped": exact + auto["auto_assigned"], "auto_assigned": auto["auto_assigned"],
            "needs_decision": auto["needs_decision"], "unmapped": unmapped}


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


# ---- Automatic assignment (docs/spec/clinical-stats.md §3.1) --------------------------------
#
# Best effort for the lines no approved mapping matches exactly. A line is assigned when
# (1) an active mapping exists for the same test name and unit (compared after normalize_name
# and normalize_unit; laboratory, method, specimen and reference text may differ) and all such
# mappings name one metric, or else (2) its name is one of the panel's known lab names
# (clinical_reference.LAB_NAMES) and was not revoked for that metric before. The unit must fit
# the metric, and urine and blood are not mixed. Each assignment is a new approved mapping of
# the line's exact context, recorded with its basis and the person whose action triggered it,
# so it shows, verifies and can be revoked like one made by hand. Everything else stays
# unmapped with the reason (``_Rules.decide``), and pages warn about what needs a decision.

AUTO_EARLIER = "earlier_assignment"
AUTO_NAME = "lab_name_list"
_REVOKED_VERSIONS = """
SELECT v.payload FROM assay.mapping_versions v
 WHERE EXISTS (SELECT 1 FROM assay.mapping_revocations r WHERE r.mapping_id = v.mapping_id AND r.version = v.version)
"""


def _name_unit(context: dict) -> tuple[str, str]:
    name, _ = normalize_name(context.get("alias"))
    return name, normalize_unit(context.get("unit")) or ""


def _is_urine(context: dict) -> bool:
    _, removed = normalize_name(context.get("alias"))
    specimen = (context.get("specimen") or "").casefold()
    return bool(removed & URINE_WORDS) or "urin" in specimen


class _Rules:
    """The active and revoked mappings, indexed by normalized name and unit."""

    def __init__(self, conn):
        self.versions = _active_versions(conn)
        self.exact: dict[tuple, list[dict]] = {}
        self.earlier: dict[tuple, set[str]] = {}
        for version in self.versions:
            payload = version["payload"] if isinstance(version["payload"], dict) else {}
            context = payload.get("context")
            if isinstance(context, dict):
                self.exact.setdefault(_context_key(context), []).append(version)
                self.earlier.setdefault(_name_unit(context), set()).add(payload.get("canonical_metric"))
        self.revoked: set[tuple] = set()
        for row in conn.execute(_REVOKED_VERSIONS).fetchall():
            payload = row["payload"] if isinstance(row["payload"], dict) else {}
            if isinstance(payload.get("context"), dict):
                self.revoked.add((*_name_unit(payload["context"]), payload.get("canonical_metric")))

    def decide(self, context: dict) -> dict:
        """``{status, metric, basis, hint}``; status ``assign`` (metric and basis set),
        ``needs_decision``, ``revoked`` or ``other``."""
        name_unit = _name_unit(context)
        earlier = self.earlier.get(name_unit, set())
        if len(earlier) > 1:
            return {"status": "needs_decision", "metric": None, "basis": None,
                    "hint": f"Earlier assignments of this name and unit disagree ({', '.join(sorted(earlier))})."}
        if earlier:
            metric = next(iter(earlier))
            return self._checked(context, metric, AUTO_EARLIER, "assigned before under the same name and unit")
        metric, why = name_rule(context.get("alias"))
        if metric is None:
            return {"status": "other", "metric": None, "basis": None,
                    "hint": "Not a known name of a Clinical stats metric; most such tests have no graph."}
        if why:
            return {"status": "needs_decision", "metric": metric, "basis": None, "hint": why}
        if (*name_unit, metric) in self.revoked:
            return {"status": "revoked", "metric": metric, "basis": None,
                    "hint": "An assignment of this name to this metric was revoked; it is not made again automatically."}
        return self._checked(context, metric, AUTO_NAME, "a known name of this metric")

    @staticmethod
    def _checked(context: dict, metric: str, basis: str, why: str) -> dict:
        label = BY_KEY[metric].label if metric in BY_KEY else metric
        if not unit_fits(metric, context.get("unit")):
            accepted = " or ".join(sorted(BY_KEY[metric].units))
            return {"status": "needs_decision", "metric": metric, "basis": None,
                    "hint": f"Looks like {label} ({why}), but the unit {context.get('unit') or '(none)'} is not one it "
                            f"accepts ({accepted}); probably a different test."}
        if metric in BY_KEY and metric not in URINE_METRICS and _is_urine(context):
            return {"status": "needs_decision", "metric": metric, "basis": None,
                    "hint": f"Looks like {label} ({why}), but it was measured in urine; the graph is a blood value."}
        return {"status": "assign", "metric": metric, "basis": basis, "hint": f"{label}: {why}."}


def _auto_assign(conn, subject_key: str, lines: list[dict], actor: str, rules: _Rules) -> dict:
    """Assign the given unmapped, fingerprint-ready lines where a rule applies."""
    groups: dict[tuple, list[dict]] = {}
    for line in lines:
        groups.setdefault(_context_key(context_of(line)), []).append(line)
    assigned, needs_decision, created = 0, 0, 0
    for key, members in groups.items():
        context = dict(zip(CONTEXT_FIELDS, key))
        decision = rules.decide(context)
        if decision["status"] == "needs_decision":
            needs_decision += len(members)
        if decision["status"] != "assign":
            continue
        metric, basis = decision["metric"], decision["basis"]
        existing = next((v for v in rules.exact.get(key, []) if v["payload"].get("canonical_metric") == metric), None)
        reason = ("Assigned automatically: "
                  + ("the same test name and unit were assigned to this metric before."
                     if basis == AUTO_EARLIER else "the test name is a known name of this metric and the unit fits."))
        if existing:
            mapping_id, version = existing["mapping_id"], existing["version"]
        else:
            payload = {"canonical_metric": metric, "context": context,
                       "evidence_result_sha256": clinical.result_fingerprint(members[0]),
                       "created_in": "auto", "basis": basis}
            proposal = hashlib.sha256(_canonical(payload).encode()).hexdigest()
            mapping_id, version = uuid.uuid4(), 1
            _call(conn, "SELECT assay.create_mapping(%s, %s, %s, %s, %s, %s, %s)",
                  (mapping_id, subject_key, Jsonb(payload), proposal, members[0]["id"], reason, actor))
            created += 1
            rules.exact.setdefault(key, []).append({"mapping_id": mapping_id, "version": version, "payload": payload})
            rules.earlier.setdefault(_name_unit(context), set()).add(metric)
        for line in members:
            _apply(conn, subject_key, line, mapping_id, version, reason, actor)
            assigned += 1
    return {"auto_assigned": assigned, "mappings_created": created, "needs_decision": needs_decision}


def _unmapped_lines(conn, subject_key: str, document_id=None) -> list[dict]:
    rows = conn.execute(_LINES, {"subject": subject_key}).fetchall()
    ids = [row["id"] for row in rows if not row["mapped"]
           and (document_id is None or str(row["document_id"]) == str(document_id))]
    full = clinical._intake_results(conn, subject_key, ids)
    return [full[i] for i in ids if i in full]


def auto_assign_all(conn: psycopg.Connection, subject_key: str, actor: str) -> dict:
    """Apply the automatic rules to every unmapped accepted line of the subject."""
    return _auto_assign(conn, subject_key, _unmapped_lines(conn, subject_key), actor, _Rules(conn))
