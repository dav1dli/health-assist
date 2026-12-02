"""Intake reads (clinical.md §9): the queue, one upload, its pages and its original.

Queue states (latest proposal revision of each active upload, draft request, extraction):

| Status             | Condition                                                  | In the queue |
|--------------------|------------------------------------------------------------|--------------|
| extracting         | upload received, page text not extracted yet               | yes          |
| extraction_failed  | the worker could not extract it (``failure_code``)         | yes          |
| draft_requested    | an open draft request waits for the agent                  | yes          |
| drafting           | the agent has claimed the open request                     | yes          |
| draft_failed       | the latest draft request failed and nothing newer exists   | yes          |
| awaiting_draft     | page text stored, no proposal                              | yes          |
| pending            | latest revision has no decision                            | yes          |
| needs_review       | latest decision is ``defer`` or ``correct``                | yes          |
| rejected           | latest decision is ``reject``                              | no           |
| discarded          | taken out of the process (latest discard event, or an      | no           |
|                    | upload failed with ``discarded``); reopening brings it back |              |
| accepted           | a row in ``health.accepted_intakes``                       | no           |

Deleted uploads (a receipt in ``health.document_deletions``) are hidden everywhere.
Originals are verified against their stored SHA-256 before they are returned; a mismatch
raises ``IntegrityFailure``. Proposal hashes are re-verified with the proposal model
(``hash_verified``). Reads use ``health_web_read``.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

import psycopg

from . import model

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
           EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = d.id) AS accepted,
           NULL::text AS upload_status, NULL::text AS failure_code
      FROM intake.documents d
      LEFT JOIN LATERAL (SELECT revision, sha256, payload FROM intake.proposals
                          WHERE document_id = d.id ORDER BY revision DESC LIMIT 1) p ON true
     WHERE d.subject_key = %(subject)s
       AND NOT EXISTS (SELECT 1 FROM health.document_deletions deleted WHERE deleted.document_id = d.id)
       AND NOT intake.is_discarded(d.id)
    UNION ALL
    SELECT u.id, u.sha256, u.filename, u.media_type, u.received_at, NULL, NULL, NULL, false, u.status, u.failure_code
      FROM intake.uploads u
     WHERE u.subject_key = %(subject)s AND u.status <> 'extracted' AND u.failure_code IS DISTINCT FROM 'discarded'
), filtered AS (
    SELECT l.*,
           COALESCE(""" + _SAFE_DATE.format(v="l.payload->>'document_date'") + """,
                    """ + _SAFE_DATE.format(v="l.payload#>>'{pharmacy,sale_date}'") + """,
                    l.received_at::date) AS display_date,
           decision.decision AS latest_decision,
           request.id AS draft_request_id, request.status AS draft_status, request.base_revision AS draft_base,
           request.failure_code AS draft_failure_code,
           (SELECT count(*) FROM intake.review_intents ri JOIN intake.review_cards rc ON rc.id = ri.card_id
             WHERE rc.document_id = l.document_id AND rc.revision = l.revision) AS review_intent_count
      FROM latest l
      LEFT JOIN LATERAL (SELECT decision FROM intake.decisions
                          WHERE document_id = l.document_id AND revision = l.revision
                          ORDER BY id DESC LIMIT 1) decision ON true
      LEFT JOIN LATERAL (SELECT id, status, base_revision, failure_code FROM intake.draft_requests
                          WHERE document_id = l.document_id ORDER BY created_at DESC, id DESC LIMIT 1) request ON true
)
SELECT document_id, source_sha256, filename, media_type, received_at, revision, proposal_sha256,
       payload->>'title' AS title, payload->>'document_type' AS kind, display_date, accepted, latest_decision,
       CASE WHEN upload_status IN ('received', 'extracting') THEN 'extracting'
            WHEN upload_status = 'failed' THEN 'extraction_failed'
            WHEN accepted THEN 'accepted'
            WHEN draft_status = 'requested' THEN 'draft_requested'
            WHEN draft_status = 'claimed' THEN 'drafting'
            WHEN draft_status = 'failed' AND draft_base IS NOT DISTINCT FROM revision THEN 'draft_failed'
            WHEN revision IS NULL THEN 'awaiting_draft'
            WHEN latest_decision = 'reject' THEN 'rejected'
            WHEN latest_decision IN ('defer', 'correct') THEN 'needs_review' ELSE 'pending' END AS status,
       failure_code, draft_request_id, draft_status, draft_failure_code, review_intent_count,
       CASE WHEN jsonb_typeof(payload->'clarifications') = 'array'
            THEN jsonb_array_length(payload->'clarifications') ELSE 0 END AS clarification_count
  FROM filtered
 WHERE NOT accepted
   AND (revision IS NULL OR latest_decision IS DISTINCT FROM 'reject' OR draft_status IN ('requested', 'claimed'))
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
    items = [{**row, "document_id": str(row["document_id"]),
              "draft_request_id": str(row["draft_request_id"]) if row["draft_request_id"] else None} for row in rows]
    return {"items": items, "limit": limit, "offset": offset}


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


def _upload_only(conn, subject_key: str, upload_id: uuid.UUID) -> dict:
    """An upload whose page text is not extracted yet (no original served, no proposal)."""
    row = conn.execute("SELECT id, sha256, filename, media_type, bytes, status, failure_code, received_at, channel "
                       "FROM intake.uploads WHERE id = %s AND subject_key = %s AND status <> 'extracted'",
                       (upload_id, subject_key)).fetchone()
    if row is None:
        raise UploadNotFound("upload not found")
    return {"document_id": str(row["id"]), "source_sha256": row["sha256"], "filename": row["filename"],
            "media_type": row["media_type"], "bytes": row["bytes"], "page_count": None, "extraction_method": None,
            "received_at": row["received_at"],
            "status": ("discarded" if row["failure_code"] == "discarded"
                       else "extraction_failed" if row["status"] == "failed" else "extracting"),
            "discarded": row["failure_code"] == "discarded",
            "failure_code": row["failure_code"], "channel": row["channel"], "original_verified": None,
            "accepted": None, "proposal": None, "decisions": [], "review_intents": [], "draft_requests": [], "revisions": [],
            "events": _events(conn, upload_id)}


def _events(conn, upload_id: uuid.UUID) -> list[dict]:
    return conn.execute("SELECT event, revision, actor, detail, created_at FROM intake.events WHERE document_id = %s "
                        "ORDER BY id", (upload_id,)).fetchall()


def detail(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> dict:
    """Upload metadata, latest proposal (hash re-verified), decisions, draft requests (with
    their answers), the revision history with changes (``revisions.history``), events and chat
    review intents. Page text: ``pages``."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    try:
        row = _active_upload(conn, subject_key, upload_id,
                             "d.id, d.sha256, d.filename, d.media_type, d.original, d.pages, d.extraction_method, "
                             "d.received_at")
    except UploadNotFound:
        return _upload_only(conn, subject_key, upload_id)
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
        "SELECT c.revision, c.proposal_sha256, ri.choice, ri.created_at, ri.telegram_user_id, "
        "(SELECT l.acts_as FROM access.chat_links l WHERE l.platform = 'telegram' AND l.chat_user_id = ri.telegram_user_id "
        "  ORDER BY l.created_at DESC LIMIT 1) AS acts_as "
        "FROM intake.review_intents ri JOIN intake.review_cards c ON c.id = ri.card_id WHERE c.document_id = %s "
        "ORDER BY ri.created_at, ri.id", (upload_id,)).fetchall()
    requests = conn.execute(
        "SELECT id, base_revision, note, requested_by, channel, status, attempts, result_revision, failure_code, "
        "created_at, finished_at FROM intake.draft_requests WHERE document_id = %s ORDER BY created_at, id",
        (upload_id,)).fetchall()
    filed = conn.execute(
        "SELECT d.id, d.kind FROM health.source_files f JOIN health.documents d ON d.source_file_id = f.id "
        "WHERE f.subject_key = %s AND f.sha256 = %s AND f.path LIKE 'intake/%%'", (subject_key, row["sha256"])).fetchone()
    discarded = conn.execute("SELECT intake.is_discarded(%s) AS d", (upload_id,)).fetchone()["d"]
    transcription = conn.execute(
        "SELECT version, source, model, actor, created_at FROM intake.transcriptions WHERE document_id = %s "
        "ORDER BY version DESC LIMIT 1", (upload_id,)).fetchone()
    if proposal is not None:
        proposal["hash_verified"] = model.stored_hash_matches(proposal["payload"], proposal["sha256"])
    from . import revisions
    from .store import answers_of
    answers = answers_of(conn, [r["id"] for r in requests])
    return {
        "document_id": str(row["id"]), "source_sha256": row["sha256"], "filename": row["filename"],
        "media_type": row["media_type"], "bytes": len(original), "page_count": len(pages),
        "extraction_method": row["extraction_method"], "received_at": row["received_at"],
        "original_verified": True, "accepted": accepted, "proposal": proposal, "decisions": decisions,
        "review_intents": intents,
        "draft_requests": [{**r, "id": str(r["id"]), "answers": answers.get(str(r["id"]), [])} for r in requests],
        "revisions": revisions.history(conn, upload_id),
        "filed_document": filed, "discarded": discarded, "transcription": transcription,
        "events": _events(conn, upload_id),
    }


def pages(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> dict:
    """``{source_sha256, extraction_method, pages, transcription}``: the OCR page text and the
    current transcription (``{version, source, model, actor, created_at, pages}`` or None),
    both untrusted content."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    row = _active_upload(conn, subject_key, upload_id, "d.sha256, d.extraction_method, d.pages")
    transcription = conn.execute(
        "SELECT version, source, model, actor, created_at, pages FROM intake.transcriptions WHERE document_id = %s "
        "ORDER BY version DESC LIMIT 1", (upload_id,)).fetchone()
    return {"source_sha256": row["sha256"], "extraction_method": row["extraction_method"], "pages": row["pages"],
            "transcription": transcription}


def original(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> dict:
    """``{filename, media_type, original, source_sha256}`` after the hash check."""
    conn.execute("SET LOCAL statement_timeout = '5s'")
    row = _active_upload(conn, subject_key, upload_id, "d.filename, d.media_type, d.original, d.sha256")
    data = bytes(row["original"])
    _verify(data, row["sha256"])
    return {"filename": row["filename"], "media_type": row["media_type"], "original": data,
            "source_sha256": row["sha256"]}
