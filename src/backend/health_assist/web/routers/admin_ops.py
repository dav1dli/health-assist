"""Admin › Operations: system status and the job queue (admin only).

| Method | Path                              | Body / query                                                  |
|--------|-----------------------------------|---------------------------------------------------------------|
| GET    | /api/admin/system-status          | database state, server version, migrations, jobs, worker, backup |
| GET    | /api/admin/jobs                   | `before` (job id cursor), `limit` 1-100 (25)                  |
| GET    | /api/admin/jobs/{id}              | job, result, events (<= 100)                                  |
| POST   | /api/admin/jobs                   | `{kind, params, reason, confirmed: true, request_id}`; `?subject=` |
| POST   | /api/admin/jobs/{id}/cancel       | `{reason}`                                                    |

Requests only queue jobs; the worker (``health-assist jobs worker``) runs them. A new
request answers 202 with the job; repeating the same request (same ``request_id`` and
content) answers 200 with the existing job. Errors: 400 ``invalid_job_request``, 409
``request_conflict`` (request id reused for something else), 409 ``queue_full``, 404
``job_not_found``, 409 ``job_not_cancellable`` (only queued jobs can be cancelled).

The job subject comes from ``?subject=`` only: ``database_check`` takes none,
``validate_clinical`` without one checks every subject, ``refresh_wellbeing`` without one
uses the default subject.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ... import __version__, operations
from ...db import is_unavailable_error
from ..authorization import SUBJECT_PATTERN, Caller, current_caller, require, resolve_subject_for
from ..errors import ApiError, schema_not_initialized

router = APIRouter(prefix="/api/admin", dependencies=[require("admin")], tags=["admin-operations"])

Reason = Field(min_length=5, max_length=500, pattern=r"\S")


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal[operations.REQUESTABLE_KINDS]  # type: ignore[valid-type]
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = Reason
    confirmed: Literal[True]
    request_id: uuid.UUID


class JobCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Reason


def _job_error(exc: operations.JobError) -> ApiError:
    status, message = {
        "job_not_found": (404, "No such job."),
        "invalid_job_request": (400, "The job request is not valid for this kind."),
        "request_conflict": (409, "This request id was already used for a different request."),
        "queue_full": (409, "The job queue is full. Wait for queued jobs to finish."),
        "job_not_cancellable": (409, "Only queued jobs can be cancelled."),
    }[exc.code]
    return ApiError(status, exc.code, message)


def _run(request: Request, login: str, action):
    try:
        with request.app.state.database.connection(login) as conn:
            return action(conn)
    except operations.JobError as exc:
        raise _job_error(exc) from None


@router.get("/system-status")
def system_status(request: Request):
    """Always 200 for admins; database fields say ``unavailable`` when it cannot be reached."""
    settings = request.app.state.settings
    try:
        with request.app.state.database.connection("web_read") as conn:
            return operations.system_status(settings, conn, __version__)
    except Exception as exc:
        if not is_unavailable_error(exc):
            raise
    return operations.system_status(settings, None, __version__)


@router.get("/jobs")
def list_jobs(request: Request, before: uuid.UUID | None = Query(None),
              limit: int = Query(operations.JOB_PAGE_DEFAULT, ge=1, le=operations.JOB_PAGE_MAX)):
    """``{items, next_cursor}``, newest first."""
    return _run(request, "web_read", lambda conn: operations.list_jobs(conn, before, limit))


@router.get("/jobs/{job_id}")
def job_detail(request: Request, job_id: uuid.UUID = Path(...)):
    """``{job, result, events, events_truncated}``."""
    return _run(request, "web_read", lambda conn: operations.job_detail(conn, job_id))


@router.post("/jobs")
def request_job(body: JobRequest, request: Request, caller: Caller = Depends(current_caller),
                subject: str | None = Query(None, max_length=63, pattern=SUBJECT_PATTERN)):
    """Queue a job: 202 when created, 200 when the identical request already exists."""
    if body.kind == "database_check" and subject is not None:
        raise ApiError(400, "invalid_job_request", "database_check takes no subject.")
    if subject is not None or body.kind == "refresh_wellbeing":
        subject = resolve_subject_for(request, caller, subject)
        if subject is None:
            raise schema_not_initialized()
    job, created = _run(request, "web_write", lambda conn: operations.request_job(
        conn, body.request_id, body.kind, subject, body.params, body.reason, caller.identity.key))
    return JSONResponse(jsonable_encoder(job), status_code=202 if created else 200)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(body: JobCancel, request: Request, job_id: uuid.UUID = Path(...),
               caller: Caller = Depends(current_caller)):
    """Cancel a queued job; answers the cancelled job."""
    return _run(request, "web_write", lambda conn: operations.cancel_job(conn, job_id, body.reason,
                                                                         caller.identity.key))
