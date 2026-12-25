"""Operations: the job queue as seen by admins, and the system status.

Admins *request* jobs; they never run them. A request inserts a queued row through
``ops.request_job()`` (idempotent by request id, at most ``QUEUE_LIMIT`` queued or running
jobs), a queued job can be cancelled through ``ops.cancel_job()``, and the single worker
(``health_assist/jobs.py``) runs them. Every transition is audited in ``ops.job_events``.

Every function takes an open connection so the web app (pooled) and the CLI (direct)
share the code. Reads need ``health_web_read``; requests and cancellations need
``health_web_write``.
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from . import db, migrate
from .device_sync import admin as device_sync

# Kinds a caller may request; the worker registry (jobs.REGISTRY) has a handler for each.
REQUESTABLE_KINDS = ("database_check", "validate_clinical", "refresh_wellbeing")
QUEUE_LIMIT = 4  # enforced by ops.request_job()
JOB_PAGE_DEFAULT = 25
JOB_PAGE_MAX = 100
EVENT_LIMIT = 100

JOB_COLUMNS = ("j.id, j.kind, j.subject_key, j.params, j.state, j.requested_by, j.reason, j.requested_at, "
               "j.started_at, j.finished_at, j.error_code")


class JobError(Exception):
    """Base class of job request failures. ``code`` is a stable, safe error code."""

    code = "job_error"


class JobNotFound(JobError):
    code = "job_not_found"


class InvalidJobRequest(JobError):
    code = "invalid_job_request"


class RequestConflict(JobError):
    """The request id was already used for a different request."""

    code = "request_conflict"


class QueueFull(JobError):
    code = "queue_full"


class JobNotCancellable(JobError):
    """Only queued jobs can be cancelled."""

    code = "job_not_cancellable"


def _job(row: dict) -> dict:
    return {**row, "id": str(row["id"])}


# ---- Reads ----------------------------------------------------------------------------------

def list_jobs(conn: psycopg.Connection, before: uuid.UUID | None = None, limit: int = JOB_PAGE_DEFAULT) -> dict:
    """Newest first. ``before`` is the id of the last job of the previous page;
    ``next_cursor`` is the value for the next page (None on the last)."""
    if not 1 <= limit <= JOB_PAGE_MAX:
        raise ValueError("limit out of range")
    if before is not None and conn.execute("SELECT 1 FROM ops.jobs WHERE id = %s", (before,)).fetchone() is None:
        raise JobNotFound("cursor job not found")
    rows = conn.execute(
        f"SELECT {JOB_COLUMNS} FROM ops.jobs j "
        "WHERE %(before)s::uuid IS NULL "
        "   OR (j.requested_at, j.id) < (SELECT requested_at, id FROM ops.jobs WHERE id = %(before)s::uuid) "
        "ORDER BY j.requested_at DESC, j.id DESC LIMIT %(limit)s",
        {"before": before, "limit": limit + 1}).fetchall()
    items = [_job(row) for row in rows[:limit]]
    return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}


def job_detail(conn: psycopg.Connection, job_id: uuid.UUID) -> dict:
    """``{job, result, events, events_truncated}``; raises JobNotFound."""
    row = conn.execute(f"SELECT {JOB_COLUMNS} FROM ops.jobs j WHERE j.id = %s", (job_id,)).fetchone()
    if row is None:
        raise JobNotFound("job not found")
    result = conn.execute("SELECT result, recorded_by, recorded_at FROM ops.job_results WHERE job_id = %s",
                          (job_id,)).fetchone()
    events = conn.execute("SELECT id, event, actor, reason, created_at FROM ops.job_events "
                          "WHERE job_id = %s ORDER BY id LIMIT %s", (job_id, EVENT_LIMIT + 1)).fetchall()
    return {"job": _job(row), "result": result, "events": events[:EVENT_LIMIT],
            "events_truncated": len(events) > EVENT_LIMIT}


def active_jobs(conn: psycopg.Connection) -> list[dict]:
    rows = conn.execute(f"SELECT {JOB_COLUMNS} FROM ops.jobs j WHERE j.state IN ('queued', 'running') "
                        "ORDER BY j.requested_at, j.id LIMIT %s", (QUEUE_LIMIT * 4,)).fetchall()
    return [_job(row) for row in rows]


# ---- Writes ---------------------------------------------------------------------------------

def request_job(conn: psycopg.Connection, request_id: uuid.UUID, kind: str, subject_key: str | None,
                params: dict[str, Any], reason: str, actor: str) -> tuple[dict, bool]:
    """Queue a job through ``ops.request_job()``. Returns (job, created); repeating an
    identical request returns the existing job with created=False."""
    if kind not in REQUESTABLE_KINDS:
        raise InvalidJobRequest("unsupported job kind")
    existed = conn.execute("SELECT 1 FROM ops.jobs WHERE id = %s", (request_id,)).fetchone() is not None
    try:
        row = conn.execute(f"SELECT {JOB_COLUMNS} FROM ops.request_job(%s, %s, %s, %s, %s, %s) j",
                           (request_id, kind, subject_key, Jsonb(params), actor, reason.strip())).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate == "23505":  # same request id, different request
            raise RequestConflict("request id already used for a different request") from None
        if exc.sqlstate == "53400":  # 'operation queue is full'
            raise QueueFull("the job queue is full") from None
        if exc.sqlstate == "22023":
            raise InvalidJobRequest("the job request is not valid") from None
        raise
    return _job(row), not existed


def cancel_job(conn: psycopg.Connection, job_id: uuid.UUID, reason: str, actor: str) -> dict:
    """Cancel a queued job through ``ops.cancel_job()``."""
    state = conn.execute("SELECT state FROM ops.jobs WHERE id = %s", (job_id,)).fetchone()
    if state is None:
        raise JobNotFound("job not found")
    try:
        row = conn.execute(f"SELECT {JOB_COLUMNS} FROM ops.cancel_job(%s, %s, %s) j",
                           (job_id, actor, reason.strip())).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate == "22023":
            if 5 <= len(reason.strip()) <= 500:
                raise JobNotCancellable("only queued jobs can be cancelled") from None
            raise InvalidJobRequest("a reason of 5 to 500 characters is required") from None
        raise
    return _job(row)


# ---- System status --------------------------------------------------------------------------

BACKUP_FIELDS = ("last_backup_at", "file_name", "size_bytes", "sha256", "last_attempt_at", "last_result",
                 "last_error")


def _backup_unknown(note: str) -> dict:
    return {"status": "unknown", **dict.fromkeys(BACKUP_FIELDS), "note": note}


def backup_status(conn: psycopg.Connection) -> dict:
    """The backup history in ``ops.backups`` (005): ``status`` is ``ok`` (the latest attempt
    succeeded), ``failed`` (the latest attempt failed; the last good backup is still
    reported) or ``never``. ``last_backup_at``/``file_name``/``size_bytes``/``sha256``
    describe the latest successful backup."""
    last = conn.execute("SELECT finished_at, result, error_code FROM ops.backups "
                        "ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
    good = conn.execute("SELECT finished_at, file_name, size_bytes, sha256 FROM ops.backups "
                        "WHERE result = 'succeeded' ORDER BY finished_at DESC, id DESC LIMIT 1").fetchone()
    body = {"status": "never", **dict.fromkeys(BACKUP_FIELDS)}
    if last is not None:
        body.update(status="ok" if last["result"] == "succeeded" else "failed", last_attempt_at=last["finished_at"],
                    last_result=last["result"], last_error=last["error_code"])
    if good is not None:
        body.update(last_backup_at=good["finished_at"], file_name=good["file_name"], size_bytes=good["size_bytes"],
                    sha256=good["sha256"])
    return body


def worker_running(conn: psycopg.Connection) -> bool:
    """True when some session holds the worker's advisory lock (a worker is running)."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN ops.lock_ids i ON i.name = 'ops_worker' "
        "WHERE l.locktype = 'advisory' AND l.granted AND l.database = "
        "(SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND ((l.classid::bigint << 32) | l.objid::bigint) = i.lock_id AND l.objsubid = 1) AS running").fetchone()
    return bool(row["running"])


def system_status(settings, conn: psycopg.Connection | None, app_version: str) -> dict:
    """Database state, server version, migrations, active jobs, worker, backup and paired phones.

    ``conn`` (``health_web_read``) is None when the database could not be reached; the
    database fields then say ``unavailable`` and the rest is null."""
    schema_dir = settings.resolved_schema_dir()
    latest = migrate.latest_version(schema_dir)
    body: dict[str, Any] = {
        "app_version": app_version,
        "database": {"state": "unavailable", "server_version": None, "schema_version": None,
                     "latest_schema_file": latest},
        "migrations": None,
        "jobs": None,
        "backup": _backup_unknown("database unavailable"),
        "phones": None,
    }
    if conn is None:
        return body
    state = db.classify_connection(conn, latest)
    body["database"].update(state=state.state, schema_version=state.schema_version,
                            server_version=conn.execute("SHOW server_version").fetchone()["server_version"])
    listing = migrate.status(conn, schema_dir)
    body["migrations"] = {"applied": list(listing.applied), "pending": list(listing.pending),
                          "changed": list(listing.changed), "unknown": list(listing.unknown)}
    if state.state == "schema_empty":
        body["backup"] = _backup_unknown("schema not initialized")
        return body
    try:
        with conn.transaction():  # a savepoint: a schema before 005 has no ops.backups
            body["backup"] = backup_status(conn)
    except psycopg.Error as exc:
        if exc.sqlstate not in db.SCHEMA_MISSING_SQLSTATES and exc.sqlstate != "42501":
            raise
        body["backup"] = _backup_unknown("no backup history in this schema version (run db migrate)")
    try:
        with conn.transaction():  # a savepoint: an outdated schema may lack a table or grant
            body["jobs"] = {"active": active_jobs(conn), "queue_limit": QUEUE_LIMIT,
                            "worker_running": worker_running(conn), "kinds": list(REQUESTABLE_KINDS)}
    except psycopg.Error as exc:
        if exc.sqlstate not in db.SCHEMA_MISSING_SQLSTATES and exc.sqlstate != "42501":
            raise
    try:
        with conn.transaction():
            body["phones"] = device_sync.phones(conn)
    except psycopg.Error as exc:
        if exc.sqlstate not in db.SCHEMA_MISSING_SQLSTATES and exc.sqlstate != "42501":
            raise
    return body
