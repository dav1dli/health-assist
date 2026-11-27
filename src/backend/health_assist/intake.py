"""Read-only view of the intake data kept from the legacy system (clinical.md §9).

The intake service is rebuilt later (web-first); until then admins can list the approval
queue, open an upload with its latest proposal and decisions, and fetch the original.
There are no decision writes here.

Queue states (latest proposal revision of each active upload):

| Status          | Condition                                     | In the queue |
|-----------------|-----------------------------------------------|--------------|
| awaiting_draft  | upload stored, no proposal                    | yes          |
| pending         | latest revision has no decision              | yes          |
| needs_review    | latest decision is ``defer`` or ``correct``   | yes          |
| rejected        | latest decision is ``reject``                 | no           |
| accepted        | a row in ``health.accepted_intakes``          | no           |

Deleted uploads (a receipt in ``health.document_deletions``) are hidden everywhere.
Originals are verified against their stored SHA-256 before they are returned; a mismatch
raises ``IntegrityFailure``. Proposal hashes are reported as stored: re-hashing needs the
proposal model of the rebuilt intake and is not done here. Reads use ``health_web_read``.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

import psycopg

DOCUMENT_TYPES = ("laboratory", "prescription", "pharmacy_receipt", "other")
QUEUE_PAGE_DEFAULT = 50
QUEUE_PAGE_MAX = 100
QUEUE_OFFSET_MAX = 100000
QUERY_MAX = 200


class IntakeError(Exception):
    code = "intake_error"


class UploadNotFound(IntakeError):
    code = "document_not_found"


class UploadDeleted(IntakeError):
    code = "document_deleted"


class IntegrityFailure(IntakeError):
    code = "integrity_failed"


# A proposal date as a date, or NULL when absent or not a valid YYYY-MM-DD.
_SAFE_DATE = ("CASE WHEN {v} ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}$' AND pg_input_is_valid({v}, 'date') "
              "THEN ({v})::date END")

_QUEUE_SQL = """
WITH latest AS (
    SELECT d.id AS document_id, d.sha256 AS source_sha256, d.filename, d.media_type, d.received_at,
           p.revision, p.sha256 AS proposal_sha256, p.payload,
           EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = d.id) AS accepted
      FROM intake.documents d
      LEFT JOIN LATERAL (SELECT revision, sha256, payload FROM intake.proposals
                          WHERE document_id = d.id ORDER BY revision DESC LIMIT 1) p ON true
     WHERE d.subject_key = %(subject)s
       AND NOT EXISTS (SELECT 1 FROM health.document_deletions deleted WHERE deleted.document_id = d.id)
), filtered AS (
    SELECT l.*,
           COALESCE(""" + _SAFE_DATE.format(v="l.payload->>'document_date'") + """,
                    """ + _SAFE_DATE.format(v="l.payload#>>'{pharmacy,sale_date}'") + """,
                    l.received_at::date) AS display_date,
           decision.decision AS latest_decision,
           (SELECT count(*) FROM intake.review_intents ri JOIN intake.review_cards rc ON rc.id = ri.card_id
             WHERE rc.document_id = l.document_id AND rc.revision = l.revision) AS review_intent_count
      FROM latest l
      LEFT JOIN LATERAL (SELECT decision FROM intake.decisions
                          WHERE document_id = l.document_id AND revision = l.revision
                          ORDER BY id DESC LIMIT 1) decision ON true
)
SELECT document_id, source_sha256, filename, media_type, received_at, revision, proposal_sha256,
       payload->>'title' AS title, payload->>'document_type' AS kind, display_date, accepted, latest_decision,
       CASE WHEN accepted THEN 'accepted' WHEN revision IS NULL THEN 'awaiting_draft'
            WHEN latest_decision = 'reject' THEN 'rejected'
            WHEN latest_decision IN ('defer', 'correct') THEN 'needs_review' ELSE 'pending' END AS status,
       review_intent_count,
       CASE WHEN jsonb_typeof(payload->'clarifications') = 'array'
            THEN jsonb_array_length(payload->'clarifications') ELSE 0 END AS clarification_count
  FROM filtered
 WHERE NOT accepted AND (revision IS NULL OR latest_decision IS DISTINCT FROM 'reject')
   AND (%(start)s::date IS NULL OR display_date >= %(start)s::date)
   AND (%(end)s::date IS NULL OR display_date <= %(end)s::date)
   AND (%(kind)s::text IS NULL OR payload->>'document_type' = %(kind)s::text)
   AND (%(query)s = '' OR position(lower(%(query)s) IN lower(filename || ' ' || COALESCE(payload->>'title', ''))) > 0)
 ORDER BY display_date DESC, received_at DESC, document_id
 LIMIT %(limit)s OFFSET %(offset)s
"""


def queue(conn: psycopg.Connection, subject_key: str, start: date | None = None, end: date | None = None,
          query: str = "", kind: str | None = None, limit: int = QUEUE_PAGE_DEFAULT, offset: int = 0) -> dict:
    """Uploads waiting for a decision, newest document date first."""
    if start and end and start > end:
        raise ValueError("start must not be after end")
    if kind is not None and kind not in DOCUMENT_TYPES:
        raise ValueError("unknown document type")
    if not 1 <= limit <= QUEUE_PAGE_MAX or not 0 <= offset <= QUEUE_OFFSET_MAX or len(query) > QUERY_MAX:
        raise ValueError("paging or query out of range")
    conn.execute("SET LOCAL statement_timeout = '5s'")
    rows = conn.execute(_QUEUE_SQL, {"subject": subject_key, "start": start, "end": end, "kind": kind,
                                     "query": query.strip(), "limit": limit, "offset": offset}).fetchall()
    return {"items": [{**row, "document_id": str(row["document_id"])} for row in rows],
            "limit": limit, "offset": offset}


def _active_upload(conn, subject_key: str, upload_id: uuid.UUID, columns: str) -> dict:
    row = conn.execute(
        f"SELECT {columns}, EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = d.id) AS deleted "
        "FROM intake.documents d WHERE d.id = %s AND d.subject_key = %s", (upload_id, subject_key)).fetchone()
    if row is None:
        raise UploadNotFound("upload not found")
    if row.pop("deleted"):
        raise UploadDeleted("upload was removed from the active library")
    return row


def _verify(original: bytes, sha256: str) -> None:
    if hashlib.sha256(original).hexdigest() != sha256:
        raise IntegrityFailure("stored original failed its integrity check")


def detail(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> dict:
    """Upload metadata, latest proposal, decisions and chat review intents."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    row = _active_upload(conn, subject_key, upload_id,
                         "d.id, d.sha256, d.filename, d.media_type, d.original, d.pages, d.extraction_method, "
                         "d.received_at")
    original = bytes(row.pop("original"))
    _verify(original, row["sha256"])
    pages = row.pop("pages")
    proposal = conn.execute(
        "SELECT revision, sha256, payload, created_at FROM intake.proposals WHERE document_id = %s "
        "ORDER BY revision DESC LIMIT 1", (upload_id,)).fetchone()
    accepted = conn.execute("SELECT revision, proposal_sha256, source_file_id FROM health.accepted_intakes "
                            "WHERE document_id = %s", (upload_id,)).fetchone()
    decisions = conn.execute(
        "SELECT id, revision, proposal_sha256, decision, reviewer, reason, clarifications_acknowledged, decided_at "
        "FROM intake.decisions WHERE document_id = %s ORDER BY id", (upload_id,)).fetchall()
    intents = conn.execute(
        "SELECT c.revision, ri.choice, ri.created_at FROM intake.review_intents ri "
        "JOIN intake.review_cards c ON c.id = ri.card_id WHERE c.document_id = %s ORDER BY ri.created_at, ri.id",
        (upload_id,)).fetchall()
    if proposal is not None:
        proposal["hash_verified"] = False  # see the module docstring
    return {
        "document_id": str(row["id"]), "source_sha256": row["sha256"], "filename": row["filename"],
        "media_type": row["media_type"], "bytes": len(original), "page_count": len(pages),
        "extraction_method": row["extraction_method"], "received_at": row["received_at"],
        "original_verified": True, "accepted": accepted, "proposal": proposal, "decisions": decisions,
        "review_intents": intents,
    }


def original(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> dict:
    """``{filename, media_type, original, source_sha256}`` after the hash check."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    row = _active_upload(conn, subject_key, upload_id, "d.filename, d.media_type, d.original, d.sha256")
    data = bytes(row["original"])
    _verify(data, row["sha256"])
    return {"filename": row["filename"], "media_type": row["media_type"], "original": data,
            "source_sha256": row["sha256"]}
