"""Filed-document deletion (clinical.md §6): plan, then tombstone through the SQL function.

Only a document filed from an intake upload can be deleted: its source file is clinical,
``reviewed_medical``, under ``intake/`` and has no raw source records. Documents loaded
from a bundle (structured evidence with records) are protected. Deletion writes a receipt
in ``health.document_deletions`` through ``health.delete_filed_document()``; reads then hide
the document. Nothing is physically removed and there is no undelete.

The caller first reads the plan, then deletes with the plan's snapshot (source hash,
latest proposal revision and hash, accepted flag), the exactly typed original filename
and a reason. The filename is compared with the stored filename here (the legacy code
compared the typed value with itself) and again by the SQL function, which also re-checks
the snapshot under the clinical filing lock.

Plans read with ``health_web_read``; deletion runs as ``health_web_write``.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

DELETION_MODE = "remove_from_active_library_retain_audit"

# Why a document cannot be deleted (plan field ``protected_reason``).
PROTECTED_REASONS = {
    "not_intake_upload": "The document was not filed from an intake upload (e.g. it came from a bundle).",
    "not_clinical_reviewed": "The source is not a reviewed clinical document.",
    "not_intake_path": "The source file is not stored under intake/.",
    "has_source_records": "Structured evidence (source records) was imported from this source.",
}

_PLAN_SQL = """
SELECT d.id AS document_id, d.subject_key, sf.sha256 AS source_sha256, sf.path, sf.evidence_domain,
       sf.ingest_source, upload.id AS upload_id,
       COALESCE(upload.filename, regexp_replace(sf.path, '^.*/', '')) AS filename,
       p.revision, p.sha256 AS proposal_sha256,
       EXISTS (SELECT 1 FROM health.accepted_intakes a
                WHERE a.document_id = upload.id AND a.subject_key = d.subject_key) AS accepted,
       EXISTS (SELECT 1 FROM health.source_records r WHERE r.source_file_id = sf.id) AS has_records,
       (SELECT count(*) FROM assay.active_applications application
         WHERE EXISTS (SELECT 1 FROM health.intake_laboratory_results result
                        WHERE result.document_id = upload.id
                          AND result.id IN (application.result_id, application.mapping_evidence_result_id)))
           AS affected_mapped_results
  FROM health.documents d
  JOIN health.source_files sf ON sf.id = d.source_file_id AND sf.subject_key = d.subject_key
  LEFT JOIN intake.documents upload ON upload.sha256 = sf.sha256 AND upload.subject_key = d.subject_key
  LEFT JOIN LATERAL (SELECT revision, sha256 FROM intake.proposals
                      WHERE document_id = upload.id ORDER BY revision DESC LIMIT 1) p ON true
 WHERE d.id = %(document_id)s AND d.subject_key = %(subject)s
   AND NOT EXISTS (SELECT 1 FROM health.document_deletions deleted
                    WHERE deleted.filed_document_id = d.id OR deleted.source_file_id = sf.id)
"""


class DeletionError(Exception):
    code = "deletion_error"


class DocumentNotFound(DeletionError):
    """No such active document for this subject (unknown, other subject, or deleted)."""

    code = "document_not_found"


class DocumentProtected(DeletionError):
    code = "document_protected"

    def __init__(self, reason: str | None):
        super().__init__(reason or "protected")
        self.reason = reason


class FilenameMismatch(DeletionError):
    code = "filename_mismatch"


class InvalidDeletionRequest(DeletionError):
    code = "invalid_deletion_request"


class DeletionConflict(DeletionError):
    """The document changed since the plan was read."""

    code = "deletion_conflict"


@dataclass(frozen=True)
class Snapshot:
    """What the caller saw in the plan."""

    source_sha256: str
    revision: int | None
    proposal_sha256: str | None
    accepted: bool


def plan(conn: psycopg.Connection, subject_key: str, document_id: int) -> dict:
    """The deletion plan of one active filed document of ``subject_key``."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    row = conn.execute(_PLAN_SQL, {"document_id": document_id, "subject": subject_key}).fetchone()
    if row is None:
        raise DocumentNotFound("document not found")
    if row["upload_id"] is None:
        reason = "not_intake_upload"
    elif row["evidence_domain"] != "clinical" or row["ingest_source"] != "reviewed_medical":
        reason = "not_clinical_reviewed"
    elif not row["path"].startswith("intake/"):
        reason = "not_intake_path"
    elif row["has_records"]:
        reason = "has_source_records"
    else:
        reason = None
    return {
        "document_id": row["document_id"], "subject": row["subject_key"], "filename": row["filename"],
        "source_sha256": row["source_sha256"], "upload_id": str(row["upload_id"]) if row["upload_id"] else None,
        "revision": row["revision"], "proposal_sha256": row["proposal_sha256"], "accepted": row["accepted"],
        "can_delete": reason is None, "protected_reason": reason,
        "protected_message": PROTECTED_REASONS.get(reason) if reason else None,
        "affected_mapped_results": int(row["affected_mapped_results"]), "deletion_mode": DELETION_MODE,
    }


def check_request(current: dict, snapshot: Snapshot, typed_filename: str) -> None:
    """Refuse a deletion whose plan is protected, whose filename is not the stored one, or
    whose snapshot is stale. ``current`` is a freshly read plan."""
    if not current["can_delete"]:
        raise DocumentProtected(current["protected_reason"])
    if typed_filename != current["filename"]:
        raise FilenameMismatch("the typed filename does not match the original filename")
    if (snapshot.source_sha256, snapshot.revision, snapshot.proposal_sha256, snapshot.accepted) != (
            current["source_sha256"], current["revision"], current["proposal_sha256"], current["accepted"]):
        raise DeletionConflict("the document changed since the plan was read")


def delete(read_conn: psycopg.Connection, write_conn: psycopg.Connection, subject_key: str, document_id: int,
           snapshot: Snapshot, typed_filename: str, reason: str, actor: str) -> dict:
    """Check the request against a fresh plan, then tombstone the document through
    ``health.delete_filed_document()`` (which re-checks everything under its lock)."""
    if not 5 <= len(reason.strip()) <= 500:
        raise InvalidDeletionRequest("a reason of 5 to 500 characters is required")
    current = plan(read_conn, subject_key, document_id)
    read_conn.rollback()
    check_request(current, snapshot, typed_filename)
    try:
        write_conn.execute(
            "SELECT health.delete_filed_document(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (subject_key, document_id, snapshot.source_sha256, snapshot.revision, snapshot.proposal_sha256,
             snapshot.accepted, typed_filename, actor, reason.strip()))
    except psycopg.Error as exc:
        if exc.sqlstate == "40001":
            raise DeletionConflict("the document changed since the plan was read") from None
        if exc.sqlstate == "22023":
            raise DocumentProtected(None) from None
        raise
    return {"document_id": document_id, "deleted": True, "deletion_mode": DELETION_MODE}
