"""Admin › Intake: read-only approval queue (admin only, subject-scoped).

| Method | Path                                        | Query                                                  |
|--------|---------------------------------------------|--------------------------------------------------------|
| GET    | /api/admin/intake/queue                     | `start,end` (YYYY-MM-DD), `query`≤200, `kind`, `limit` 1-100 (50), `offset` 0-100000, `subject` |
| GET    | /api/admin/intake/documents/{id}            | upload, latest proposal, decisions, review intents     |
| GET    | /api/admin/intake/documents/{id}/original   | the original bytes, hash-verified                      |

There is no decision endpoint until intake is rebuilt: the legacy decision paths
(``/api/review/documents/{id}/decision``, ``/api/admin/intake/documents/{id}/decision``)
match no route and answer 404. Errors: 404 ``document_not_found`` (unknown or another
subject's upload), 410 ``document_deleted``, 409 ``integrity_failed`` (stored bytes do not
match their SHA-256), 400 ``invalid_filter``.
"""

from __future__ import annotations

import uuid
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import Response

from ... import intake
from ..authorization import require, resolve_subject
from ..errors import ApiError
from .profile import IsoDate

router = APIRouter(prefix="/api/admin/intake", dependencies=[require("admin")], tags=["admin-intake"])


def _error(exc: intake.IntakeError) -> ApiError:
    status, message = {
        "document_not_found": (404, "No such upload for this subject."),
        "document_deleted": (410, "This upload was removed from the active library."),
        "integrity_failed": (409, "The stored original failed its integrity check."),
    }[exc.code]
    return ApiError(status, exc.code, message)


def _read(request: Request, action):
    try:
        with request.app.state.database.connection("web_read") as conn:
            return action(conn)
    except intake.IntakeError as exc:
        raise _error(exc) from None


@router.get("/queue")
def queue(request: Request, subject: str | None = Depends(resolve_subject),
          start: IsoDate | None = Query(None), end: IsoDate | None = Query(None),
          query: str = Query("", max_length=intake.QUERY_MAX),
          kind: Literal[intake.DOCUMENT_TYPES] | None = Query(None),  # type: ignore[valid-type]
          limit: int = Query(intake.QUEUE_PAGE_DEFAULT, ge=1, le=intake.QUEUE_PAGE_MAX),
          offset: int = Query(0, ge=0, le=intake.QUEUE_OFFSET_MAX)):
    """``{items, limit, offset}``: uploads awaiting a draft or a decision."""
    if subject is None:
        return {"items": [], "limit": limit, "offset": offset}
    if start and end and start > end:
        raise ApiError(400, "invalid_filter", "start must not be after end.")
    return _read(request, lambda conn: intake.queue(conn, subject, start, end, query, kind, limit, offset))


@router.get("/documents/{upload_id}")
def detail(request: Request, upload_id: uuid.UUID = Path(...), subject: str | None = Depends(resolve_subject)):
    """Upload metadata (no page text), latest proposal with its payload, decisions."""
    if subject is None:
        raise ApiError(404, "document_not_found", "No such upload for this subject.")
    return _read(request, lambda conn: intake.detail(conn, subject, upload_id))


@router.get("/documents/{upload_id}/original")
def original(request: Request, upload_id: uuid.UUID = Path(...), subject: str | None = Depends(resolve_subject)):
    """The original file, shown inline with its stored media type."""
    if subject is None:
        raise ApiError(404, "document_not_found", "No such upload for this subject.")
    data = _read(request, lambda conn: intake.original(conn, subject, upload_id))
    name = quote(data["filename"].replace("/", "_").replace("\\", "_"))
    return Response(data["original"], media_type=data["media_type"], headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{name}",
        "X-Health-Source-Sha256": data["source_sha256"],
    })
