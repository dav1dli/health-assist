"""The agent side of intake (the intake service, login ``health_intake_agent``).

The agent works only on draft requests: it lists the open ones, claims one (a lease of 20
minutes), reads the OCR text and the page images of that upload, writes a transcription
read from the images and a proposal, or closes the request with a failure code. Every read
of document content and every write is bound to a request the calling actor has claimed;
nothing here can decide, accept or file. Requests of every subject are served: each was
made, with consent, by a person allowed to act for that subject.
"""

from __future__ import annotations

import uuid

import psycopg
from psycopg.types.json import Jsonb

from . import model, render
from .store import InvalidProposal, Refused, _call, answers_of, current_transcription

PENDING_MAX = 10
FAILURE_CODES = ("unreadable", "not_a_medical_document", "needs_clearer_original")

_OPEN = """
SELECT r.id, r.document_id, r.base_revision, r.note, r.created_at, r.attempts, d.filename, d.media_type,
       jsonb_array_length(d.pages) AS page_count
  FROM intake.draft_requests r
  JOIN intake.documents d ON d.id = r.document_id
 WHERE (r.status = 'requested' OR (r.status = 'claimed' AND r.lease_until < now()))
   AND NOT intake.is_discarded(r.document_id)
   AND NOT EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = r.document_id)
   AND NOT EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = r.document_id)
 ORDER BY r.created_at, r.id
 LIMIT %s
"""


def pending(conn: psycopg.Connection, limit: int = PENDING_MAX) -> list[dict]:
    """Open draft requests, oldest first (no document content)."""
    rows = conn.execute(_OPEN, (min(max(limit, 1), PENDING_MAX),)).fetchall()
    return [{**row, "id": str(row["id"]), "document_id": str(row["document_id"])} for row in rows]


def _claimed(conn: psycopg.Connection, request_id: uuid.UUID, actor: str) -> dict:
    row = conn.execute(
        "SELECT r.*, d.filename, d.media_type, d.pages, d.sha256 AS source_sha256 FROM intake.draft_requests r "
        "JOIN intake.documents d ON d.id = r.document_id WHERE r.id = %s", (request_id,)).fetchone()
    if row is None or row["status"] != "claimed" or row["claimed_by"] != actor:
        raise Refused("the draft request is not claimed by this agent; claim it first")
    if conn.execute("SELECT lease_until < now() AS over FROM intake.draft_requests WHERE id = %s",
                    (request_id,)).fetchone()["over"]:
        raise Refused("the claim expired; claim the request again")
    return row


def claim(conn: psycopg.Connection, request_id: uuid.UUID | None, actor: str) -> dict | None:
    """Claim the given open request (or the oldest). What the agent needs to start: the
    upload's name, type and page count, the note and the person's answers to open questions
    (``[{question, answer}]``, person statements, not evidence), the base revision's proposal when
    revising, and the current transcription version. None when nothing is open."""
    row = _call(conn, "SELECT * FROM intake.claim_draft(%s, %s)", (request_id, actor))[0]
    if row["id"] is None:
        return None
    conn.commit()  # the claim stands even if a later read fails
    claimed = _claimed(conn, row["id"], actor)
    base = None
    if claimed["base_revision"] is not None:
        base = conn.execute("SELECT revision, payload FROM intake.proposals WHERE document_id = %s AND revision = %s",
                            (claimed["document_id"], claimed["base_revision"])).fetchone()
    transcription = current_transcription(conn, claimed["document_id"])
    return {"request_id": str(claimed["id"]), "document_id": str(claimed["document_id"]),
            "filename": claimed["filename"], "media_type": claimed["media_type"],
            "page_count": len(claimed["pages"]), "note": claimed["note"],
            "answers": answers_of(conn, [claimed["id"]]).get(str(claimed["id"]), []), "attempt": claimed["attempts"],
            "lease_until": claimed["lease_until"], "base_revision": claimed["base_revision"],
            "base_proposal": base["payload"] if base else None,
            "transcription_version": transcription[0] if transcription else None,
            "has_page_images": claimed["media_type"] != "text/markdown"}


def _page(row: dict, page: int) -> int:
    if not 1 <= page <= len(row["pages"]):
        raise Refused(f"the upload has {len(row['pages'])} page(s)")
    return page


def read_page(conn: psycopg.Connection, request_id: uuid.UUID, page: int, actor: str) -> dict:
    """The OCR text of one page and, if one exists, the current transcription of it."""
    row = _claimed(conn, request_id, actor)
    _page(row, page)
    transcription = current_transcription(conn, row["document_id"])
    return {"page": page, "page_count": len(row["pages"]), "ocr_text": row["pages"][page - 1],
            "transcription_version": transcription[0] if transcription else None,
            "transcription_text": transcription[1][page - 1] if transcription else None}


def page_image(conn: psycopg.Connection, request_id: uuid.UUID, page: int, part: str, actor: str) -> bytes:
    """PNG of one page (or its top or bottom part) of the claimed upload."""
    row = _claimed(conn, request_id, actor)
    _page(row, page)
    if row["media_type"] == "text/markdown":
        raise Refused("a Markdown upload has no page image; use the page text")
    if part not in render.PARTS:
        raise Refused("part is whole, top or bottom")
    original = conn.execute("SELECT original FROM intake.documents WHERE id = %s", (row["document_id"],)).fetchone()
    try:
        return render.isolated_render(bytes(original["original"]), row["media_type"], page, part)
    except render.RenderFailed:
        raise Refused("the page image could not be rendered") from None


def transcribe(conn: psycopg.Connection, request_id: uuid.UUID, pages: list[str], model_label: str | None,
               actor: str) -> dict:
    """Store the page texts read from the images (one per page); returns the new version."""
    if not isinstance(pages, list) or not all(isinstance(page, str) for page in pages):
        raise Refused("a transcription is a list with one text per page")
    row = _call(conn, "SELECT intake.agent_transcribe(%s, %s, %s, %s) AS version",
                (request_id, Jsonb(pages), (model_label or "")[:200] or None, actor))[0]
    return {"request_id": str(request_id), "transcription_version": row["version"]}


def propose(conn: psycopg.Connection, request_id: uuid.UUID, expected_revision: int | None, proposal: dict,
            actor: str) -> dict:
    """Validate the proposal against the OCR text and the current transcription and store it
    as the next revision; completes the request."""
    row = _claimed(conn, request_id, actor)
    try:
        payload, sha256 = model.prepare(proposal, row["pages"], None, current_transcription(conn, row["document_id"]))
    except model.ProposalInvalid as exc:
        raise InvalidProposal(str(exc)) from None
    result = _call(conn, "SELECT * FROM intake.agent_propose(%s, %s, %s, %s, %s)",
                   (request_id, expected_revision, Jsonb(payload), sha256, actor))[0]
    return {"request_id": str(request_id), "document_id": str(row["document_id"]), **result}


def fail(conn: psycopg.Connection, request_id: uuid.UUID, code: str, actor: str) -> dict:
    if code not in FAILURE_CODES:
        raise Refused(f"the failure code is one of {', '.join(FAILURE_CODES)}")
    _call(conn, "SELECT intake.fail_draft(%s, %s, %s)", (request_id, code, actor))
    return {"request_id": str(request_id), "status": "failed", "failure_code": code}
