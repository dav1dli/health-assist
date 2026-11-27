"""Clinical validation: generic structural checks of the stored evidence (clinical.md §8).

Replaces the legacy ``validate`` (Python asserts with dataset-specific counts). Every
check here holds for any correct database, whatever its contents: there are no expected
counts, metric names or document names. Each check counts the rows that break one rule
and reports up to ``EXAMPLE_LIMIT`` row ids; it never reports row contents.

| Check                          | Rule                                                                    |
|--------------------------------|-------------------------------------------------------------------------|
| observation_provenance         | every observation cites at least one source record                     |
| observation_domain             | an observation's domain equals the domain of every file it cites       |
| clinical_reviewed_no_instants  | reviewed clinical observations have no instant, time zone or epoch     |
| clinical_date_only             | day-precision clinical observations have a date and no instant         |
| clinical_record_types          | reviewed clinical records are laboratory.result or body_scan.assessment |
| exact_observations_rule        | health.exact_observations is exactly the rows its rule selects          |
| exact_observations_unit        | every exact observation has a unit                                     |
| hash_formats                   | source, record, semantic, upload and proposal hashes are 64 lower-hex  |
| deletion_receipts              | receipts point at a filed intake upload with the same hash             |

The report is ``{"status": "passed"|"failed", "subject": key|None, "checks": [...],
"counts": {...}}``; ``counts`` describe the data (not expectations). Runs on any login
that can read ``health`` and the ``id, subject_key, sha256`` columns of
``intake.documents`` (``health_web_read`` for ``db check``, ``health_stats_writer`` in the
worker); it only reads.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

EXAMPLE_LIMIT = 5
HEX64 = "'^[a-f0-9]{64}$'"
REVIEWED_RECORD_TYPES = ("laboratory.result", "body_scan.assessment")


@dataclass(frozen=True)
class Check:
    name: str
    description: str
    # SELECT returning one column ``id`` per offending row; may use %(subject)s
    # (NULL = every subject).
    offenders: str


_SUBJECT = "(%(subject)s::text IS NULL OR {alias}.subject_key = %(subject)s::text)"


def _subject(alias: str) -> str:
    return _SUBJECT.format(alias=alias)


CHECKS: tuple[Check, ...] = (
    Check("observation_provenance", "Every observation cites at least one source record.",
          f"SELECT o.id FROM health.observations o WHERE {_subject('o')} "
          "AND NOT EXISTS (SELECT 1 FROM health.observation_sources s WHERE s.observation_id = o.id)"),
    Check("observation_domain", "An observation's evidence domain equals the domain of the files it cites.",
          f"SELECT DISTINCT o.id FROM health.observations o "
          "JOIN health.observation_sources s ON s.observation_id = o.id "
          "JOIN health.source_records r ON r.id = s.record_id "
          "JOIN health.source_files f ON f.id = r.source_file_id "
          f"WHERE {_subject('o')} AND f.evidence_domain <> o.evidence_domain"),
    Check("clinical_reviewed_no_instants",
          "Reviewed clinical observations keep the recorded date and local time only: no instant, "
          "time zone or epoch is invented.",
          f"SELECT o.id FROM health.observations o WHERE {_subject('o')} "
          "AND o.evidence_domain = 'clinical' AND o.ingest_source = 'reviewed_medical' "
          "AND (o.start_at IS NOT NULL OR o.end_at IS NOT NULL OR o.timezone_name IS NOT NULL "
          "     OR o.start_epoch_ms IS NOT NULL OR o.end_epoch_ms IS NOT NULL)"),
    Check("clinical_date_only", "Clinical observations with day precision have a collection date and no instant.",
          f"SELECT o.id FROM health.observations o WHERE {_subject('o')} "
          "AND o.evidence_domain = 'clinical' AND o.time_precision = 'day' "
          "AND (o.collection_date IS NULL OR o.start_at IS NOT NULL OR o.end_at IS NOT NULL "
          "     OR o.timezone_name IS NOT NULL)"),
    Check("clinical_record_types",
          "Reviewed clinical source records are laboratory.result or body_scan.assessment.",
          "SELECT r.id FROM health.source_records r "
          "JOIN health.source_files f ON f.id = r.source_file_id "
          f"WHERE {_subject('r')} AND f.evidence_domain = 'clinical' AND f.ingest_source = 'reviewed_medical' "
          "AND r.type_code NOT IN ('" + "', '".join(REVIEWED_RECORD_TYPES) + "')"),
    Check("exact_observations_rule",
          "health.exact_observations holds exactly the clinical, exact, numeric, preferred, valid, "
          "unit-confirmed, measured observations.",
          "SELECT coalesce(e.id, o.id) AS id FROM "
          f"  (SELECT x.id FROM health.exact_observations x WHERE {_subject('x')}) e "
          "FULL JOIN "
          f"  (SELECT y.id FROM health.observations y WHERE {_subject('y')} "
          "     AND y.evidence_domain = 'clinical' AND y.qualifier = '=' AND y.value_num IS NOT NULL "
          "     AND y.is_preferred AND y.quality_status = 'valid' AND y.unit_status = 'confirmed' "
          "     AND y.origin IN ('clinical', 'device', 'manual')) o "
          "ON o.id = e.id WHERE e.id IS NULL OR o.id IS NULL"),
    Check("exact_observations_unit", "Every exact observation has a unit.",
          f"SELECT e.id FROM health.exact_observations e WHERE {_subject('e')} AND e.unit IS NULL"),
    Check("hash_formats",
          "Source file, record, semantic, upload, proposal and receipt hashes are 64 lower-case hex digits.",
          f"SELECT f.id FROM health.source_files f WHERE {_subject('f')} AND f.sha256 !~ {HEX64} "
          f"UNION ALL SELECT r.id FROM health.source_records r WHERE {_subject('r')} AND r.record_hash !~ {HEX64} "
          f"UNION ALL SELECT o.id FROM health.observations o WHERE {_subject('o')} AND o.semantic_key !~ {HEX64} "
          "UNION ALL SELECT a.source_file_id FROM health.accepted_intakes a "
          f"  WHERE {_subject('a')} AND a.proposal_sha256 !~ {HEX64} "
          "UNION ALL SELECT d.filed_document_id FROM health.document_deletions d "
          f"  WHERE {_subject('d')} AND d.source_sha256 !~ {HEX64}"),
    Check("deletion_receipts",
          "Each deletion receipt names a filed clinical intake document whose source file and upload carry "
          "the receipt's hash.",
          "SELECT d.filed_document_id AS id FROM health.document_deletions d "
          "LEFT JOIN health.documents doc ON doc.id = d.filed_document_id AND doc.subject_key = d.subject_key "
          "LEFT JOIN health.source_files f ON f.id = d.source_file_id AND f.subject_key = d.subject_key "
          "LEFT JOIN intake.documents u ON u.id = d.document_id AND u.subject_key = d.subject_key "
          f"WHERE {_subject('d')} AND (doc.id IS NULL OR f.id IS NULL OR u.id IS NULL "
          "  OR doc.source_file_id IS DISTINCT FROM d.source_file_id "
          "  OR f.sha256 IS DISTINCT FROM d.source_sha256 OR u.sha256 IS DISTINCT FROM d.source_sha256 "
          "  OR f.path NOT LIKE 'intake/%%' OR f.evidence_domain <> 'clinical' "
          "  OR f.ingest_source <> 'reviewed_medical')"),
)

_COUNTS = (
    ("source_files", "SELECT count(*) FROM health.source_files t WHERE {s}"),
    ("source_records", "SELECT count(*) FROM health.source_records t WHERE {s}"),
    ("clinical_observations", "SELECT count(*) FROM health.observations t WHERE {s} AND t.evidence_domain = 'clinical'"),
    ("wellbeing_observations",
     "SELECT count(*) FROM health.observations t WHERE {s} AND t.evidence_domain = 'wellbeing'"),
    ("exact_observations", "SELECT count(*) FROM health.exact_observations t WHERE {s}"),
    ("documents", "SELECT count(*) FROM health.documents t WHERE {s}"),
    ("accepted_intakes", "SELECT count(*) FROM health.accepted_intakes t WHERE {s}"),
    ("deleted_documents", "SELECT count(*) FROM health.document_deletions t WHERE {s}"),
)


# Per-statement limit for a validation run (each check is one statement).
VALIDATION_TIMEOUT_SECONDS = 600


def run_check(conn: psycopg.Connection, check: Check, subject: str | None) -> dict:
    row = conn.execute(
        f"WITH offenders AS ({check.offenders}) "
        "SELECT count(*) AS violations, "
        "       (SELECT coalesce(array_agg(id ORDER BY id), '{}') FROM "
        "          (SELECT DISTINCT id FROM offenders ORDER BY id LIMIT %(examples)s) e) AS examples "
        "FROM offenders",
        {"subject": subject, "examples": EXAMPLE_LIMIT}).fetchone()
    return {"name": check.name, "description": check.description,
            "status": "passed" if row["violations"] == 0 else "failed",
            "violations": int(row["violations"]), "example_ids": [int(i) for i in row["examples"]]}


def validate_clinical(conn: psycopg.Connection, subject: str | None = None) -> dict:
    """Run every check on one snapshot; ``subject`` None checks all subjects."""
    if not conn.autocommit and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    if not conn.autocommit:
        # Whole-database checks scan millions of rows. The login's short timeout is meant for
        # web requests; this deliberate admin operation gets its own, for this transaction only.
        conn.execute(f"SET LOCAL statement_timeout = '{VALIDATION_TIMEOUT_SECONDS}s'")
    checks = [run_check(conn, check, subject) for check in CHECKS]
    counts = {name: int(conn.execute(query.format(s=_subject("t")), {"subject": subject}).fetchone()["count"])
              for name, query in _COUNTS}
    if not conn.autocommit:
        conn.rollback()
    failed = [c["name"] for c in checks if c["status"] == "failed"]
    return {"status": "failed" if failed else "passed", "subject": subject, "failed_checks": failed,
            "checks": checks, "counts": counts}
