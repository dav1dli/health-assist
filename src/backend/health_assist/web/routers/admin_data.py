"""Admin › Data: filed-document deletion (admin only, subject-scoped).

| Method | Path                                    | Body / query                                                |
|--------|-----------------------------------------|-------------------------------------------------------------|
| GET    | /api/admin/documents/{id}/deletion      | `?subject=`; the deletion plan                              |
| POST   | /api/admin/documents/{id}/delete        | `{source_sha256, revision, proposal_sha256, accepted, filename, reason, confirmed: true}` |

``{id}`` is the filed document id (``health.documents.id``) of the selected subject; a
document of another subject is 404 ``document_not_found``. Delete outcomes: 409
``document_protected`` (with ``protected_reason``), 400 ``filename_mismatch`` (the typed
filename is not the stored original filename), 409 ``deletion_conflict`` (the document
changed since the plan was read), 200 ``{document_id, deleted: true, deletion_mode}``.
Job requests for data refreshes use ``POST /api/admin/jobs`` (admin_ops.py).
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Request
from pydantic import BaseModel, ConfigDict, Field

from ... import deletion
from ..authorization import Caller, current_caller, require, resolve_subject
from ..errors import ApiError, schema_not_initialized

router = APIRouter(prefix="/api/admin/documents", dependencies=[require("admin")], tags=["admin-data"])

DocumentId = Path(..., ge=1, le=9223372036854775807)
Sha256 = Field(pattern=r"^[a-f0-9]{64}$")


class DeletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_sha256: str = Sha256
    revision: int | None = Field(ge=1, le=2147483647)
    proposal_sha256: str | None = Sha256
    accepted: bool
    filename: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=5, max_length=500)
    confirmed: Literal[True]


def _error(exc: deletion.DeletionError) -> ApiError:
    if isinstance(exc, deletion.DocumentNotFound):
        return ApiError(404, exc.code, "No such filed document for this subject.")
    if isinstance(exc, deletion.DocumentProtected):
        return ApiError(409, exc.code, "This document cannot be deleted.",
                        extra={"protected_reason": exc.reason})
    if isinstance(exc, deletion.FilenameMismatch):
        return ApiError(400, exc.code, "Type the exact original filename to confirm the deletion.")
    if isinstance(exc, deletion.InvalidDeletionRequest):
        return ApiError(400, exc.code, "A reason of 5 to 500 characters is required.")
    return ApiError(409, "deletion_conflict", "The document changed. Review the deletion plan again.")


@router.get("/{document_id}/deletion")
def deletion_plan(request: Request, document_id: int = DocumentId, subject: str | None = Depends(resolve_subject)):
    """The plan: hashes, latest proposal revision, accepted flag, whether it can be deleted
    and why not, and how many active assay mappings depend on its results."""
    if subject is None:
        raise schema_not_initialized()
    try:
        with request.app.state.database.connection("web_read") as conn:
            return deletion.plan(conn, subject, document_id)
    except deletion.DeletionError as exc:
        raise _error(exc) from None


@router.post("/{document_id}/delete")
def delete_document(body: DeletionRequest, request: Request, document_id: int = DocumentId,
                    subject: str | None = Depends(resolve_subject), caller: Caller = Depends(current_caller)):
    """Tombstone the document (receipt in health.document_deletions); there is no undelete."""
    if subject is None:
        raise schema_not_initialized()
    snapshot = deletion.Snapshot(body.source_sha256, body.revision, body.proposal_sha256, body.accepted)
    database = request.app.state.database
    try:
        with database.connection("web_read") as read_conn, database.connection("web_write") as write_conn:
            return deletion.delete(read_conn, write_conn, subject, document_id, snapshot, body.filename,
                                   body.reason, caller.identity.key)
    except deletion.DeletionError as exc:
        raise _error(exc) from None
