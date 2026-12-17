"""Intake writes through the SQL functions of 007_intake_write (docs/spec/intake.md).

Every function takes a connection as ``health_web_write`` (the worker functions as
``health_stats_writer``) inside the caller's transaction; the caller commits. The SQL
functions take the ``clinical_filing`` lock and re-check the hashes the caller saw:

| SQLSTATE | Raised here as | Meaning |
|---|---|---|
| 40001 | ``StaleView`` | the upload, revision or proposal changed since the caller read it |
| 22023 | ``Refused`` | the action is not allowed in the current state (message from the function) |
| 23505 | ``Conflict`` | an open draft request exists, or an id was reused for another request |

Messages come from the functions and the proposal model; they never contain document
content.
"""

from __future__ import annotations

import uuid
from typing import Literal

import psycopg
from psycopg.types.json import Jsonb

from . import extract, model
from .view import IntakeError, IntegrityFailure, UploadNotFound

Channel = Literal["web", "telegram", "cli"]
Decision = Literal["accept", "reject", "defer"]
NOTE_MAX = 1000
ANSWERS_MAX = model.CLARIFICATIONS_MAX
REASON_MAX = 2000


class StaleView(IntakeError):
    code = "stale_view"


class Refused(IntakeError):
    code = "intake_refused"


class Conflict(IntakeError):
    code = "intake_conflict"


class InvalidUpload(IntakeError):
    code = "invalid_upload"


class InvalidProposal(IntakeError):
    code = "invalid_proposal"


def _call(conn: psycopg.Connection, query: str, params: tuple) -> list[dict]:
    try:
        with conn.transaction():  # savepoint: a refusal leaves the caller's transaction usable
            return conn.execute(query, params).fetchall()
    except psycopg.Error as exc:
        message = _message(exc)
        if exc.sqlstate == "40001":
            raise StaleView(message) from None
        if exc.sqlstate == "22023":
            if message == "upload not found":
                raise UploadNotFound(message) from None
            if "integrity check" in message:
                raise IntegrityFailure(message) from None
            raise Refused(message) from None
        if exc.sqlstate == "23505":
            raise Conflict(message) from None
        raise


def _message(exc: psycopg.Error) -> str:
    primary = getattr(exc.diag, "message_primary", None) if exc.diag else None
    return (primary or type(exc).__name__)[:300]


# ---- Uploads ----------------------------------------------------------------------------

def receive(conn: psycopg.Connection, subject_key: str, filename: str, data: bytes, channel: Channel,
            actor: str, upload_id: uuid.UUID | None = None) -> dict:
    """Store an original and queue its extraction. ``{document_id, sha256, status,
    duplicate, media_type, filename}``; the same bytes again return the existing upload."""
    name = extract.safe_filename(filename)
    try:
        media = extract.media_type(data, name)
    except extract.ExtractionFailed as exc:
        raise InvalidUpload("only PDF, JPEG, PNG and UTF-8 Markdown (.md) files of at most 10 MiB are accepted"
                            if exc.code == "unsupported_file" else f"the file is not usable ({exc.code})") from None
    row = _call(conn, "SELECT * FROM intake.receive_upload(%s, %s, %s, %s, %s, %s, %s)",
                (upload_id or uuid.uuid4(), subject_key, name, media, data, channel, actor))[0]
    return {**row, "document_id": str(row["document_id"]), "media_type": media, "filename": name}


def retry_extraction(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, actor: str) -> dict:
    row = _call(conn, "SELECT id, status FROM intake.retry_extraction(%s, %s, %s)", (upload_id, subject_key, actor))[0]
    return {"document_id": str(row["id"]), "status": row["status"]}


def discard(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str, reason: str,
            actor: str) -> dict:
    """Take an upload out of the process (not deleted; reopening brings it back)."""
    reason = (reason or "").strip()
    if not 1 <= len(reason) <= 500:
        raise Refused("a reason of 1 to 500 characters is required")
    _call(conn, "SELECT intake.discard_upload(%s, %s, %s, %s, %s)", (upload_id, subject_key, expected_source, reason, actor))
    return {"document_id": str(upload_id), "discarded": True}


def reopen(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, actor: str) -> dict:
    _call(conn, "SELECT intake.reopen_upload(%s, %s, %s)", (upload_id, subject_key, actor))
    return {"document_id": str(upload_id), "discarded": False}


# ---- Draft requests ---------------------------------------------------------------------

def _request(row: dict) -> dict:
    return {**row, "id": str(row["id"]), "document_id": str(row["document_id"])}


def request_draft(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
                  base_revision: int | None, note: str | None, channel: Channel, actor: str,
                  request_id: uuid.UUID | None = None, answers: list[dict] | None = None) -> dict:
    """Ask the agent to draft (``base_revision`` None) or revise the latest revision. The
    caller has obtained the requester's consent to send the page text to the model.

    ``answers`` (revisions only): ``[{question, answer}]``, each question an open question of
    the base revision exactly as written there; empty answers are left out (013_intake_answers)."""
    if note is not None and len(note.strip()) > NOTE_MAX:
        raise Refused(f"the note is limited to {NOTE_MAX} characters")
    if answers:
        if len(answers) > ANSWERS_MAX:
            raise Refused(f"at most {ANSWERS_MAX} answers")
        for item in answers:
            if len((item.get("answer") or "").strip()) > NOTE_MAX:
                raise Refused(f"an answer is limited to {NOTE_MAX} characters")
        row = _call(conn, "SELECT * FROM intake.request_revision(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (request_id or uuid.uuid4(), upload_id, subject_key, expected_source, base_revision, note,
                     Jsonb([{"question": item["question"], "answer": item.get("answer") or ""} for item in answers]),
                     channel, actor))[0]
    else:
        row = _call(conn, "SELECT * FROM intake.request_draft(%s, %s, %s, %s, %s, %s, %s, %s)",
                    (request_id or uuid.uuid4(), upload_id, subject_key, expected_source, base_revision, note, channel,
                     actor))[0]
    return _request(row)


def answers_of(conn: psycopg.Connection, request_ids: list) -> dict[str, list[dict]]:
    """``{request id: [{question, answer}]}`` in the order given."""
    if not request_ids:
        return {}
    rows = conn.execute("SELECT request_id, question, answer FROM intake.draft_answers WHERE request_id = ANY(%s) "
                        "ORDER BY request_id, position", (list(request_ids),)).fetchall()
    result: dict[str, list[dict]] = {}
    for row in rows:
        result.setdefault(str(row["request_id"]), []).append({"question": row["question"], "answer": row["answer"]})
    return result


def cancel_draft(conn: psycopg.Connection, subject_key: str, request_id: uuid.UUID, actor: str) -> dict:
    return _request(_call(conn, "SELECT * FROM intake.cancel_draft(%s, %s, %s)", (request_id, subject_key, actor))[0])


# ---- Proposals ----------------------------------------------------------------------------

def _pages(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID) -> list[str]:
    row = conn.execute("SELECT pages FROM intake.documents WHERE id = %s AND subject_key = %s",
                       (upload_id, subject_key)).fetchone()
    if row is None:
        raise UploadNotFound("upload not found")
    return row["pages"]


def current_transcription(conn: psycopg.Connection, upload_id: uuid.UUID) -> tuple[int, list[str]] | None:
    row = conn.execute("SELECT version, pages FROM intake.transcriptions WHERE document_id = %s "
                       "ORDER BY version DESC LIMIT 1", (upload_id,)).fetchone()
    return (row["version"], row["pages"]) if row else None


def correct_transcription(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
                          expected_version: int | None, pages: list[str], actor: str) -> dict:
    """A person writes or corrects the page transcription (new version, source ``person``)."""
    if not isinstance(pages, list) or not all(isinstance(page, str) for page in pages):
        raise Refused("a transcription is one text per page")
    row = _call(conn, "SELECT intake.correct_transcription(%s, %s, %s, %s, %s, %s) AS version",
                (upload_id, subject_key, expected_source, expected_version, Jsonb(pages), actor))[0]
    return {"document_id": str(upload_id), "version": row["version"]}


def propose(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
            expected_revision: int | None, proposal: dict, actor: str, request_id: uuid.UUID | None = None,
            label: str | None = None) -> dict:
    """Validate a proposal against the page text and store it as the next revision.

    Without ``request_id`` it is a person's revision (the web form): labelled
    ``human_form`` and superseding an open draft request. With ``request_id`` it is the
    agent's draft for its claimed request. ``{revision, sha256, duplicate}``."""
    pages = _pages(conn, subject_key, upload_id)
    try:
        payload, sha256 = model.prepare(proposal, pages, (label or model.FORM_MODEL) if request_id is None else None,
                                        current_transcription(conn, upload_id))
    except model.ProposalInvalid as exc:
        raise InvalidProposal(str(exc)) from None
    row = _call(conn, "SELECT * FROM intake.add_proposal(%s, %s, %s, %s, %s, %s, %s, %s)",
                (upload_id, subject_key, expected_source, expected_revision, Jsonb(payload), sha256, request_id,
                 actor))[0]
    return dict(row)


# ---- Decisions and filing -------------------------------------------------------------------

def decide(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
           expected_revision: int, expected_proposal: str, decision: Decision, reason: str,
           acknowledge_clarifications: bool, actor: str) -> dict:
    """Accept, reject or defer the latest revision. The stored proposal is re-hashed first:
    a payload that no longer matches its hash is never filed."""
    reason = (reason or "").strip()
    if not 1 <= len(reason) <= REASON_MAX:
        raise Refused(f"a reason of 1 to {REASON_MAX} characters is required")
    stored = conn.execute("SELECT payload FROM intake.proposals WHERE document_id = %s AND revision = %s "
                          "AND sha256 = %s AND subject_key = %s",
                          (upload_id, expected_revision, expected_proposal, subject_key)).fetchone()
    if stored is None:
        raise StaleView("the reviewed revision is no longer the latest")
    if not model.stored_hash_matches(stored["payload"], expected_proposal):
        raise IntegrityFailure("stored proposal failed its integrity check")
    row = _call(conn, "SELECT * FROM intake.decide(%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (upload_id, subject_key, expected_source, expected_revision, expected_proposal, decision, reason,
                 acknowledge_clarifications, actor))[0]
    mapping = {"lines_mapped": 0, "auto_assigned": 0, "needs_decision": 0, "unmapped": 0}
    if row["decision"] == "accept":
        # Lab lines join their Clinical stats metric at once: approved mappings, then the automatic rules.
        from .. import assay_mapping
        mapping = assay_mapping.apply_for_document(conn, subject_key, upload_id, actor)
    return {"decision_id": row["id"], "document_id": str(row["document_id"]), "revision": row["revision"],
            "decision": row["decision"], "accepted": row["decision"] == "accept", **mapping}


def file_unverified(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
                    actor: str) -> dict:
    """File the page text as an unverified document. ``{filed_document_id, duplicate}``."""
    return dict(_call(conn, "SELECT * FROM intake.file_unverified(%s, %s, %s, %s)",
                      (upload_id, subject_key, expected_source, actor))[0])


def draft_from_table(conn: psycopg.Connection, subject_key: str, upload_id: uuid.UUID, expected_source: str,
                     expected_revision: int | None, heading: str, actor: str) -> dict:
    """A revision read deterministically from a lab history table of the page text (one lab
    line per test and date, labelled ``table_parser``); the person reviews and accepts it."""
    from . import table

    row = conn.execute("SELECT filename, pages FROM intake.documents WHERE id = %s AND subject_key = %s",
                       (upload_id, subject_key)).fetchone()
    if row is None:
        raise UploadNotFound("upload not found")
    parsed = table.read_table(row["pages"], heading)
    if not parsed["lines"]:
        raise Refused("no values read from the table: " + "; ".join(parsed["issues"] or ["the table is empty"]))
    result = propose(conn, subject_key, upload_id, expected_source, expected_revision,
                     table.proposal(row["filename"], heading, parsed), actor, label=table.TABLE_MODEL)
    return {**result, "lines": len(parsed["lines"]), "issues": parsed["issues"]}
