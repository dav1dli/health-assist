"""The Telegram side of intake (intake service, login ``health_intake_agent``).

Every operation names the Telegram user; the database resolves it through an active
``access.chat_links`` row to a subject and the web identity it acts as, and refuses unlinked
users. A Telegram Accept/Reject is recorded as a choice for the exact revision on the card;
nothing is decided here: a person confirms the choice in the web app.
"""

from __future__ import annotations

import uuid

import psycopg

from . import extract
from .store import InvalidUpload, _call

CHOICES = ("accept", "reject")


def upload(conn: psycopg.Connection, chat_user_id: str, filename: str, data: bytes, consent: bool) -> dict:
    """Store a Telegram upload for the linked user; with ``consent`` (the caption) a draft
    request follows as soon as the text is read."""
    name = extract.safe_filename(filename)
    try:
        media = extract.media_type(data, name)
    except extract.ExtractionFailed:
        raise InvalidUpload("only PDF, JPEG, PNG and UTF-8 Markdown (.md) files of at most 10 MiB are accepted") from None
    row = _call(conn, "SELECT * FROM intake.chat_upload(%s, %s, %s, %s, %s, %s)",
                (chat_user_id, uuid.uuid4(), name, media, data, consent))[0]
    return {"document_id": str(row["document_id"]), "source_sha256": row["sha256"], "status": row["status"],
            "duplicate": row["duplicate"], "filename": name, "media_type": media, "draft_requested": consent}


def review_card(conn: psycopg.Connection, chat_user_id: str, document_id: uuid.UUID) -> dict:
    """The latest revision of the linked user's upload as a review card (valid 30 minutes)."""
    row = _call(conn, "SELECT * FROM intake.create_review_card(%s, %s)", (chat_user_id, document_id))[0]
    return {"card_id": str(row["card_id"]), "document_id": str(row["document_id"]), "revision": row["revision"],
            "source_sha256": row["source_sha256"], "proposal_sha256": row["proposal_sha256"],
            "proposal": row["payload"], "filename": row["filename"], "expires_at": row["expires_at"]}


def review_intent(conn: psycopg.Connection, chat_user_id: str, card_id: uuid.UUID, choice: str) -> dict:
    """Record Accept or Reject for the card's revision (a choice; confirmed in the web app)."""
    if choice not in CHOICES:
        raise InvalidUpload("the choice is accept or reject")
    row = _call(conn, "SELECT * FROM intake.record_review_intent(%s, %s, %s)", (chat_user_id, card_id, choice))[0]
    return {"document_id": str(row["document_id"]), "revision": row["revision"], "choice": row["choice"],
            "duplicate": row["duplicate"]}


def request_revision(conn: psycopg.Connection, document_id: uuid.UUID, note: str, actor: str) -> dict:
    """The agent asks, for the person in the chat, for a revision with the person's note."""
    row = _call(conn, "SELECT * FROM intake.agent_request_revision(%s, %s, %s)", (document_id, note, actor))[0]
    return {"request_id": str(row["id"]), "document_id": str(row["document_id"]), "base_revision": row["base_revision"],
            "status": row["status"]}


_RECENT = """
SELECT d.id AS document_id, d.filename, d.media_type, d.received_at, jsonb_array_length(d.pages) AS page_count,
       p.revision, p.payload->>'title' AS title, p.payload->>'document_type' AS kind,
       CASE WHEN jsonb_typeof(p.payload->'clarifications') = 'array'
            THEN p.payload->'clarifications' ELSE '[]'::jsonb END AS clarifications,
       EXISTS (SELECT 1 FROM health.accepted_intakes a WHERE a.document_id = d.id) AS accepted,
       (SELECT r.status FROM intake.draft_requests r WHERE r.document_id = d.id ORDER BY r.created_at DESC LIMIT 1)
           AS draft_status
  FROM intake.documents d
  LEFT JOIN LATERAL (SELECT revision, payload FROM intake.proposals WHERE document_id = d.id
                      ORDER BY revision DESC LIMIT 1) p ON true
 WHERE NOT intake.is_discarded(d.id)
   AND NOT EXISTS (SELECT 1 FROM health.document_deletions x WHERE x.document_id = d.id)
 ORDER BY d.received_at DESC
 LIMIT %s
"""


def recent(conn: psycopg.Connection, limit: int = 10) -> list[dict]:
    """Recent uploads with their latest draft's title, kind, revision and open questions (no
    document text), so the agent can find the document the person talks about."""
    rows = conn.execute(_RECENT, (min(max(limit, 1), 20),)).fetchall()
    return [{**row, "document_id": str(row["document_id"])} for row in rows]
