"""Intake: upload, extraction status, draft requests, proposals, review and filing
(clinical.md §9, docs/spec/intake.md). Subject-scoped like every data route.

Reads (role ``reader``):

| Method | Path | Returns |
|---|---|---|
| GET | /api/intake/queue | `{items, limit, offset}`; `start,end` (YYYY-MM-DD), `query`≤200, `kind`, `limit` 1-100 (50), `offset` 0-100000 |
| GET | /api/intake/documents/{id} | upload, latest proposal (hash re-verified), decisions, draft requests with answers, revision history with changes, events |
| GET | /api/intake/documents/{id}/revisions/{n} | one earlier revision (payload, hash re-verified) |
| GET | /api/intake/documents/{id}/pages | the extracted page text (untrusted document content) |
| GET | /api/intake/documents/{id}/original | the original bytes, hash-verified |

Writes (role ``user``; the actor is the caller's identity):

| Method | Path | Body |
|---|---|---|
| POST | /api/intake/uploads?filename= | the file itself, `application/octet-stream`, at most 10 MiB (201) |
| POST | /api/intake/documents/{id}/retry-extraction | `{}` |
| POST | /api/intake/documents/{id}/draft-requests | `{expected_source, base_revision, note, answers, consent: true}` (201); `answers` `[{question, answer}]` for open questions of the base revision |
| POST | /api/intake/draft-requests/{id}/cancel | `{}` |
| POST | /api/intake/documents/{id}/proposals | `{expected_source, expected_revision, proposal}` (at most 512 KiB; 201) |
| POST | /api/intake/documents/{id}/decisions | `{expected_source, expected_revision, expected_proposal, decision, reason, acknowledge_clarifications}` |
| POST | /api/intake/documents/{id}/file-unverified | `{expected_source}` |
| POST | /api/intake/documents/{id}/discard | `{expected_source, reason}` |
| POST | /api/intake/documents/{id}/transcriptions | `{expected_source, expected_version, pages}` (at most 1 MiB; 201) |
| GET  | /api/intake/documents/{id}/table?heading= | (reader) preview of a lab history table: columns, rows with their values, issues |
| POST | /api/intake/documents/{id}/table-draft | `{expected_source, expected_revision, heading}`: a revision with one lab line per test and date (201) |
| POST | /api/intake/from-document/{document_id} | `{}`: copy a filed document's original (e.g. an imported Markdown transcription) into intake (201) |
| POST | /api/intake/documents/{id}/reopen | `{}` |

Errors: 404 `document_not_found`, 410 `document_deleted`, 409 `integrity_failed`,
409 `stale_view` (reload and review again), 409 `intake_refused` (not allowed in this
state; the message says why), 409 `draft_request_open`, 400 `invalid_upload`,
400 `invalid_proposal`, 400 `invalid_filter`.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal
from urllib.parse import quote

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from ... import intake
from ...db import SCHEMA_MISSING_SQLSTATES
from ...intake import revisions, store
from ..authorization import Caller, current_caller, require, resolve_subject
from ..errors import ApiError, schema_not_initialized
from .profile import IsoDate

read_router = APIRouter(prefix="/api/intake", dependencies=[require("reader")], tags=["intake"])
write_router = APIRouter(prefix="/api/intake", dependencies=[require("user")], tags=["intake"])

UPLOAD_PATH = "/api/intake/uploads"
UPLOAD_MAX_BYTES = 10 * 1024 * 1024
PROPOSAL_MAX_BYTES = 512 * 1024
SHA256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]

_ERRORS = {
    "document_not_found": (404, "No such upload for this subject."),
    "document_deleted": (410, "This upload was removed from the active library."),
    "integrity_failed": (409, "The stored original or proposal failed its integrity check."),
    "stale_view": (409, None),
    "intake_refused": (409, None),
    "intake_conflict": (409, None),
    "invalid_upload": (400, None),
    "invalid_proposal": (400, None),
}


def _error(exc: intake.IntakeError) -> ApiError:
    status, message = _ERRORS[exc.code]
    code = {"intake_conflict": "draft_request_open"}.get(exc.code, exc.code)
    if exc.code == "stale_view":
        message = f"{exc} Reload the upload and review it again."
    return ApiError(status, code, message or str(exc))


def _need(subject: str | None) -> str:
    if subject is None:
        raise schema_not_initialized()
    return subject


def _run(request: Request, login: str, action):
    try:
        with request.app.state.database.connection(login) as conn:
            return action(conn)
    except intake.IntakeError as exc:
        raise _error(exc) from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES or exc.sqlstate == "42883":  # schema older than 007
            raise schema_not_initialized() from None
        raise


# ---- Reads -------------------------------------------------------------------------------------

@read_router.get("/queue")
def queue(request: Request, subject: str | None = Depends(resolve_subject),
          start: IsoDate | None = Query(None), end: IsoDate | None = Query(None),
          query: str = Query("", max_length=intake.QUERY_MAX),
          kind: Literal[intake.DOCUMENT_TYPES] | None = Query(None),  # type: ignore[valid-type]
          limit: int = Query(intake.QUEUE_PAGE_DEFAULT, ge=1, le=intake.QUEUE_PAGE_MAX),
          offset: int = Query(0, ge=0, le=intake.QUEUE_OFFSET_MAX)):
    """``{items, limit, offset}``: uploads in progress or awaiting a decision."""
    if subject is None:
        return {"items": [], "limit": limit, "offset": offset}
    if start and end and start > end:
        raise ApiError(400, "invalid_filter", "start must not be after end.")
    try:
        return _run(request, "web_read", lambda conn: intake.queue(conn, subject, start, end, query, kind, limit, offset))
    except ApiError as exc:
        if exc.code == "schema_not_initialized":
            return {"items": [], "limit": limit, "offset": offset}
        raise


@read_router.get("/documents/{upload_id}")
def detail(request: Request, upload_id: uuid.UUID = Path(...), subject: str | None = Depends(resolve_subject)):
    """Upload metadata, latest proposal with its payload and hash check, decisions, draft
    requests and events (no page text)."""
    return _run(request, "web_read", lambda conn: intake.detail(conn, _need(subject), upload_id))


@read_router.get("/documents/{upload_id}/revisions/{number}")
def revision(request: Request, upload_id: uuid.UUID = Path(...), number: int = Path(..., ge=1, le=100000),
             subject: str | None = Depends(resolve_subject)):
    """One stored revision (payload and hash check), e.g. to compare with the latest."""
    return _run(request, "web_read", lambda conn: revisions.revision(conn, _need(subject), upload_id, number))


@read_router.get("/documents/{upload_id}/pages")
def pages(request: Request, upload_id: uuid.UUID = Path(...), subject: str | None = Depends(resolve_subject)):
    """``{source_sha256, extraction_method, pages}``: the extracted text, untrusted content."""
    return _run(request, "web_read", lambda conn: intake.pages(conn, _need(subject), upload_id))


@read_router.get("/documents/{upload_id}/original")
def original(request: Request, upload_id: uuid.UUID = Path(...), subject: str | None = Depends(resolve_subject)):
    """The original file, shown inline with its stored media type."""
    data = _run(request, "web_read", lambda conn: intake.original(conn, _need(subject), upload_id))
    name = quote(data["filename"].replace("/", "_").replace("\\", "_"))
    return Response(data["original"], media_type=data["media_type"], headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{name}",
        "X-Health-Source-Sha256": data["source_sha256"],
    })


# ---- Writes ------------------------------------------------------------------------------------

class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Strict):
    pass


class AnswerIn(Strict):
    question: str = Field(min_length=1, max_length=500)
    answer: str = Field("", max_length=store.NOTE_MAX)


class DraftRequestIn(Strict):
    expected_source: SHA256
    base_revision: int | None = Field(None, ge=1)
    note: str | None = Field(None, max_length=store.NOTE_MAX)
    answers: list[AnswerIn] = Field(default_factory=list, max_length=store.ANSWERS_MAX)
    consent: Literal[True] = Field(description="The requester agrees to send the page text to the configured model.")


class ProposalIn(Strict):
    expected_source: SHA256
    expected_revision: int | None = Field(None, ge=1)
    proposal: dict[str, Any]


class DecisionIn(Strict):
    expected_source: SHA256
    expected_revision: int = Field(ge=1)
    expected_proposal: SHA256
    decision: Literal["accept", "reject", "defer"]
    reason: str = Field(min_length=1, max_length=store.REASON_MAX)
    acknowledge_clarifications: bool = False


class FileIn(Strict):
    expected_source: SHA256


class TranscriptionIn(Strict):
    expected_source: SHA256
    expected_version: int | None = Field(None, ge=1)
    pages: list[Annotated[str, Field(max_length=30000)]] = Field(min_length=1, max_length=30)


class DiscardIn(Strict):
    expected_source: SHA256
    reason: str = Field(min_length=1, max_length=500)


@write_router.post("/uploads", status_code=201)
async def upload(request: Request, filename: str = Query(..., min_length=1, max_length=255),
                 subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Store an original (the raw request body) and queue its extraction. The same file
    again returns the existing upload with ``duplicate: true`` (200)."""
    data = await request.body()
    if not 0 < len(data) <= UPLOAD_MAX_BYTES:
        raise ApiError(400, "invalid_upload", "The file is empty or larger than 10 MiB.")
    result = await run_in_threadpool(_run, request, "web_write", lambda conn: store.receive(
        conn, _need(subject), filename, data, "web", caller.identity.key))
    return JSONResponse(result, status_code=200 if result["duplicate"] else 201)


@write_router.post("/documents/{upload_id}/retry-extraction")
def retry_extraction(body_in: Empty, request: Request, upload_id: uuid.UUID = Path(...),
                     subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Queue a failed extraction again."""
    return _run(request, "web_write", lambda conn: store.retry_extraction(conn, _need(subject), upload_id,
                                                                          caller.identity.key))


@write_router.post("/documents/{upload_id}/draft-requests", status_code=201)
def request_draft(body_in: DraftRequestIn, request: Request, upload_id: uuid.UUID = Path(...),
                  subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Ask the agent to draft (no base) or revise the latest revision, with an optional note and
    answers to the base revision's open questions."""
    return _run(request, "web_write", lambda conn: store.request_draft(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.base_revision, body_in.note, "web",
        caller.identity.key, answers=[item.model_dump() for item in body_in.answers]))


@write_router.post("/draft-requests/{request_id}/cancel")
def cancel_draft(body_in: Empty, request: Request, request_id: uuid.UUID = Path(...),
                 subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Withdraw an open draft request."""
    return _run(request, "web_write", lambda conn: store.cancel_draft(conn, _need(subject), request_id,
                                                                      caller.identity.key))


@write_router.post("/documents/{upload_id}/proposals", status_code=201)
def propose(body_in: ProposalIn, request: Request, upload_id: uuid.UUID = Path(...),
            subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """A person's revision (labelled ``human_form``): validated against the page text and
    stored as the next revision; ``expected_revision`` is the latest revision the form
    started from (null: none)."""
    return _run(request, "web_write", lambda conn: store.propose(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.expected_revision, body_in.proposal,
        caller.identity.key))


@write_router.post("/documents/{upload_id}/decisions")
def decide(body_in: DecisionIn, request: Request, upload_id: uuid.UUID = Path(...),
           subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Accept (files the document), reject or defer the reviewed revision."""
    return _run(request, "web_write", lambda conn: store.decide(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.expected_revision,
        body_in.expected_proposal, body_in.decision, body_in.reason, body_in.acknowledge_clarifications,
        caller.identity.key))


@write_router.post("/documents/{upload_id}/file-unverified")
def file_unverified(body_in: FileIn, request: Request, upload_id: uuid.UUID = Path(...),
                    subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """File the page text as an unverified, searchable document (no structured facts)."""
    return _run(request, "web_write", lambda conn: store.file_unverified(
        conn, _need(subject), upload_id, body_in.expected_source, caller.identity.key))


@write_router.post("/documents/{upload_id}/discard")
def discard(body_in: DiscardIn, request: Request, upload_id: uuid.UUID = Path(...),
            subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Take an upload out of the process: hidden from the queue, open draft request withdrawn,
    no drafts or decisions until reopened. Nothing is deleted. Not for accepted or filed uploads."""
    return _run(request, "web_write", lambda conn: store.discard(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.reason, caller.identity.key))


@write_router.post("/documents/{upload_id}/reopen")
def reopen(body_in: Empty, request: Request, upload_id: uuid.UUID = Path(...),
           subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Bring a discarded upload back into the process."""
    return _run(request, "web_write", lambda conn: store.reopen(conn, _need(subject), upload_id, caller.identity.key))


@write_router.post("/documents/{upload_id}/transcriptions", status_code=201)
def correct_transcription(body_in: TranscriptionIn, request: Request, upload_id: uuid.UUID = Path(...),
                          subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """A person writes or corrects the page transcription (a new version; one text per page).
    ``expected_version`` is the version the edit started from (null: none)."""
    return _run(request, "web_write", lambda conn: store.correct_transcription(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.expected_version, body_in.pages,
        caller.identity.key))


@read_router.get("/documents/{upload_id}/table")
def table_preview(request: Request, upload_id: uuid.UUID = Path(...),
                  heading: str = Query(..., min_length=3, max_length=200),
                  subject: str | None = Depends(resolve_subject)):
    """What "Draft from a table" would read: the columns, each row's values (as written, whether
    they are plain numbers, removed markers) and the issues. Nothing is written."""
    from ...intake import table

    def read(conn):
        pages = intake.pages(conn, _need(subject), upload_id)["pages"]
        parsed = table.read_table(pages, heading)
        return {key: parsed[key] for key in ("found", "page", "columns", "rows", "issues")} | {"lines": len(parsed["lines"])}
    return _run(request, "web_read", read)


class TableDraftIn(Strict):
    expected_source: SHA256
    expected_revision: int | None = Field(None, ge=1)
    heading: str = Field(min_length=3, max_length=200)


@write_router.post("/documents/{upload_id}/table-draft", status_code=201)
def table_draft(body_in: TableDraftIn, request: Request, upload_id: uuid.UUID = Path(...),
                subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """A revision read from the table (labelled ``table_parser``), reviewed and accepted like any draft."""
    return _run(request, "web_write", lambda conn: store.draft_from_table(
        conn, _need(subject), upload_id, body_in.expected_source, body_in.expected_revision, body_in.heading,
        caller.identity.key))


@write_router.post("/from-document/{document_id}", status_code=201)
def from_document(body_in: Empty, request: Request, document_id: int = Path(..., ge=1),
                  subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Copy a filed document's original (hash-verified) into intake as a new upload, e.g. an imported
    transcription whose table should become lab values. The same bytes again return the existing upload."""
    from ... import clinical

    key = _need(subject)
    try:
        with request.app.state.database.connection("web_read") as conn:
            original = clinical.original(conn, key, document_id, request.app.state.settings.documents_dir)
    except clinical.DocumentNotFound:
        raise ApiError(404, "document_not_found", "No such document for this subject.") from None
    except clinical.OriginalUnavailable:
        raise ApiError(409, "original_unavailable", "The original file of this document is not available.") from None
    except clinical.IntegrityFailure:
        raise ApiError(409, "integrity_failed", "The original file failed its integrity check.") from None
    if original["source"] == "intake_upload":  # the same bytes are an intake upload already: go there
        def existing(conn):
            row = conn.execute("SELECT id, sha256, filename, media_type FROM intake.documents "
                               "WHERE subject_key = %s AND sha256 = %s", (key, original["source_sha256"])).fetchone()
            return {"document_id": str(row["id"]), "sha256": row["sha256"], "status": "extracted", "duplicate": True,
                    "media_type": row["media_type"], "filename": row["filename"]}
        return _run(request, "web_read", existing)
    return _run(request, "web_write", lambda conn: store.receive(conn, key, original["filename"], original["data"], "web",
                                                                 caller.identity.key))
