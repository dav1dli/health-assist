"""The job worker: runs queued ``ops.jobs`` one at a time as ``health_stats_writer``.

A worker holds the session-level advisory lock ``ops.lock_id('ops_worker')`` for as long
as it runs, so at most one worker is active. With the lock held it

1. marks jobs left ``running`` by a crashed worker as failed (``worker_interrupted``)
   through ``ops.recover_interrupted_jobs()``;
2. claims the oldest queued job through ``ops.start_next_job()``;
3. runs the kind's handler from ``REGISTRY`` on a separate connection;
4. records the handler's result (``ops.record_job_result()``) and the outcome
   (``ops.finish_job()``) in one transaction.

Handlers return a JSON-able result (counts and check outcomes, never row contents) or
raise ``JobFailed(error_code, result)``. Any other exception fails the job with
``operation_failed``; only the exception type is logged and stored.

| Kind              | Handler                                                                 |
|-------------------|-------------------------------------------------------------------------|
| database_check    | connectivity, database state and row counts                              |
| validate_clinical | ``validation.validate_clinical``; ``validation_failed`` when a check fails |
| refresh_wellbeing | ``wellbeing.refresh.refresh`` for the job's subject (metric, optional range) |
| intake_extract    | ``intake.worker.extract_uploads``: page text of every received upload; queued by uploads |

A queued kind without a handler (e.g. ``import_clinical`` from history) also fails with
``not_implemented``.

When no job is queued, the worker imports stored device sync batches
(``device_sync.importer.run``) and rebuilds the days they changed, including days an earlier,
interrupted run left marked; this is not a job, so it adds nothing to the job history. It does so
only while the database schema is the one this version was built for: during an update the old
worker would otherwise rebuild days a new migration marked, with the old rules.
"""

from __future__ import annotations

import logging
import re
import signal
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Iterator

import psycopg
from psycopg.types.json import Jsonb

from . import db, migrate, validation
from .intake import worker as intake_worker
from .wellbeing import refresh as wellbeing_refresh
from .config import Settings

log = logging.getLogger(__name__)

HANDLER_STATEMENT_TIMEOUT = "10min"
IMPORT_BACKOFF = 600  # seconds the device sync import pauses after an unexpected failure


class JobFailed(Exception):
    """Raise from a handler to fail the job with a known error code and a result."""

    def __init__(self, error_code: str, result: dict | None = None):
        super().__init__(error_code)
        self.error_code = error_code
        self.result = result or {}


@dataclass(frozen=True)
class JobContext:
    """What a handler gets: the job row, settings and a connection as health_stats_writer
    (non-autocommit; the worker rolls back whatever the handler leaves open)."""

    job: dict
    settings: Settings
    conn: psycopg.Connection


Handler = Callable[[JobContext], dict]


# ---- Handlers -------------------------------------------------------------------------------

_DATABASE_COUNTS = (
    ("subjects", "SELECT count(*) FROM health.subjects"),
    ("source_files", "SELECT count(*) FROM health.source_files"),
    ("clinical_observations", "SELECT count(*) FROM health.observations WHERE evidence_domain = 'clinical'"),
    ("wellbeing_observations", "SELECT count(*) FROM health.observations WHERE evidence_domain = 'wellbeing'"),
    ("documents", "SELECT count(*) FROM health.documents"),
    ("jobs", "SELECT count(*) FROM ops.jobs"),
)


def database_check(ctx: JobContext) -> dict:
    """Connectivity (the worker is connected), database state and row counts. Fails with
    ``validation_failed`` when the schema is not at the newest file."""
    conn = ctx.conn
    latest = migrate.latest_version(ctx.settings.resolved_schema_dir())
    state = db.classify_connection(conn, latest)
    result: dict[str, Any] = {
        "connected": True, "login": conn.execute("SELECT current_user AS u").fetchone()["u"],
        "server_version": conn.execute("SHOW server_version").fetchone()["server_version"],
        "database_state": state.state, "schema_version": state.schema_version, "latest_schema_file": latest,
    }
    if state.state == "ok":
        result["counts"] = {name: int(conn.execute(query).fetchone()["count"]) for name, query in _DATABASE_COUNTS}
    conn.rollback()
    if state.state != "ok":
        raise JobFailed("validation_failed", result)
    return result


def validate_clinical(ctx: JobContext) -> dict:
    """Generic clinical checks (validation.py), for the job's subject or all subjects."""
    report = validation.validate_clinical(ctx.conn, ctx.job["subject_key"])
    if report["status"] != "passed":
        raise JobFailed("validation_failed", report)
    return report


def refresh_wellbeing(ctx: JobContext) -> dict:
    """Rebuild derived wellbeing stats of the job's subject (wellbeing/refresh.py).

    Params: ``metric`` all|sleep|weight|blood_pressure|heart_rate|spo2|activity and optional
    ``start``/``end`` (inclusive YYYY-MM-DD); without a range the subject's full history is
    refreshed in bounded batches. Each batch commits on its own, so a failure keeps the
    batches already done. Result: per metric the method, range, batches, inputs, rows
    written/deleted, excluded inputs by reason and flag counts."""
    params = ctx.job["params"] or {}
    subject = ctx.job["subject_key"]
    if subject is None:
        raise JobFailed("validation_failed", {"message": "refresh_wellbeing needs a subject"})
    try:
        start = date.fromisoformat(params["start"]) if params.get("start") else None
        end = date.fromisoformat(params["end"]) if params.get("end") else None
        return wellbeing_refresh.refresh(ctx.conn, subject, params.get("metric", "all"), start, end, log.info)
    except (wellbeing_refresh.RefreshError, ValueError) as exc:
        raise JobFailed("validation_failed", {"message": str(exc)}) from None


def intake_extract(ctx: JobContext) -> dict:
    """Extract the page text of every received intake upload (intake/worker.py). Result:
    counts of extracted and failed uploads and the failure codes; never content."""
    return intake_worker.extract_uploads(ctx.conn, worker_actor())


REGISTRY: dict[str, Handler] = {
    "database_check": database_check,
    "validate_clinical": validate_clinical,
    "refresh_wellbeing": refresh_wellbeing,
    "intake_extract": intake_extract,
}


# ---- Worker ---------------------------------------------------------------------------------

def worker_actor() -> str:
    """``worker:<host name>`` (safe characters only): the actor of worker transitions."""
    host = re.sub(r"[^A-Za-z0-9._-]", "_", socket.gethostname())[:64] or "unknown"
    return f"worker:{host}"


@dataclass
class RunResult:
    """Outcome of one ``run_next``: state is ``idle`` (nothing queued), ``busy`` (another
    worker holds the lock), ``succeeded`` or ``failed``."""

    state: str
    job_id: str | None = None
    kind: str | None = None
    error_code: str | None = None
    recovered: int = 0
    result: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"state": self.state, "job_id": self.job_id, "kind": self.kind, "error_code": self.error_code,
                "recovered": self.recovered}


class Worker:
    """One worker session. Use as a context manager; ``acquire()`` takes the lock."""

    def __init__(self, settings: Settings, actor: str | None = None,
                 registry: dict[str, Handler] | None = None):
        self.settings = settings
        self.actor = actor or worker_actor()
        self.registry = REGISTRY if registry is None else registry
        self.control: psycopg.Connection | None = None
        self.locked = False
        self.recovered = 0  # jobs recovered when the lock was taken, reported by the next run_next
        self.import_paused_until = 0.0
        self.schema_reported = False

    def __enter__(self) -> "Worker":
        self.control = db.connect(self.settings, "stats_writer", application="worker", autocommit=True)
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.control is not None:
            try:
                if self.locked and not self.control.closed:
                    self.control.execute("SELECT pg_advisory_unlock(ops.lock_id('ops_worker'))")
            except psycopg.Error:
                pass  # the session ends below; the server releases the lock with it
            self.control.close()
        self.control, self.locked = None, False

    def acquire(self) -> bool:
        """Try to take the worker lock; on success recover interrupted jobs. Returns
        whether this worker now holds the lock."""
        if not self.locked:
            row = self.control.execute("SELECT pg_try_advisory_lock(ops.lock_id('ops_worker')) AS ok").fetchone()
            self.locked = bool(row["ok"])
            if self.locked:
                self.recovered = self.recover()
        return self.locked

    def recover(self) -> int:
        row = self.control.execute("SELECT ops.recover_interrupted_jobs(%s) AS n", (self.actor,)).fetchone()
        count = int(row["n"])
        if count:
            log.warning("marked %d interrupted job(s) as failed", count)
        return count

    def run_next(self, job_id=None) -> RunResult:
        """Claim and run one queued job (the oldest, or ``job_id``)."""
        if not self.acquire():
            return RunResult("busy")
        recovered, self.recovered = self.recovered, 0
        job = self.control.execute("SELECT * FROM ops.start_next_job(%s, %s)", (self.actor, job_id)).fetchone()
        if job is None or job["id"] is None:
            return RunResult("idle", recovered=recovered)
        state, error_code, result = self._execute(job)
        with self.control.transaction():
            self.control.execute("SELECT ops.record_job_result(%s, %s, %s)", (job["id"], Jsonb(result), self.actor))
            self.control.execute("SELECT * FROM ops.finish_job(%s, %s, %s, %s)",
                                 (job["id"], state, error_code, self.actor))
        log.info("job %s (%s) %s%s", job["id"], job["kind"], state, f" ({error_code})" if error_code else "")
        return RunResult(state, str(job["id"]), job["kind"], error_code, recovered, result)

    def _execute(self, job: dict) -> tuple[str, str | None, dict]:
        handler = self.registry.get(job["kind"])
        if handler is None:
            return "failed", "not_implemented", {"message": f"no handler for job kind {job['kind']}"}
        try:
            with self._handler_connection() as conn:
                result = handler(JobContext(job, self.settings, conn))
            return "succeeded", None, _jsonable(result)
        except JobFailed as failure:
            return "failed", failure.error_code, _jsonable(failure.result)
        except Exception as exc:  # noqa: BLE001 - a failing handler must not stop the worker
            log.error("job %s (%s) raised %s", job["id"], job["kind"], type(exc).__name__)
            log.debug("job handler exception", exc_info=exc)
            return "failed", "operation_failed", {"exception": type(exc).__name__}

    def import_device_batches(self) -> dict | None:
        """While no job is queued: import stored device sync batches (device_sync/importer.py)
        and rebuild the days they change. None when there is nothing to do. A failure is
        logged and the import pauses for IMPORT_BACKOFF; it never stops the worker."""
        from .device_sync import importer
        if not self.locked or time.monotonic() < self.import_paused_until:
            return None
        if not importer.available(self.control) or not importer.has_work(self.control):
            return None
        latest = migrate.latest_version(self.settings.resolved_schema_dir())
        state = db.classify_connection(self.control, latest)
        if state.state != "ok":
            if not self.schema_reported:
                log.warning("device sync import waits: the database schema is %s, this version needs %s",
                            state.schema_version, latest)
                self.schema_reported = True
            return None
        self.schema_reported = False
        try:
            with self._handler_connection() as conn:
                report = importer.run(conn, self.actor, progress=log.info)
            if report["rebuild_failed"]:  # still marked: retried after the pause
                self.import_paused_until = time.monotonic() + IMPORT_BACKOFF
            return report
        except Exception as exc:  # noqa: BLE001 - an import failure must not stop the worker
            if db.is_unavailable_error(exc):
                raise
            log.error("device sync import raised %s; pausing for %ds", type(exc).__name__, IMPORT_BACKOFF)
            log.debug("device sync import exception", exc_info=exc)
            self.import_paused_until = time.monotonic() + IMPORT_BACKOFF
            return None

    @contextmanager
    def _handler_connection(self) -> Iterator[psycopg.Connection]:
        conn = db.connect(self.settings, "stats_writer", application="worker-job")
        try:
            conn.execute(f"SET statement_timeout = '{HANDLER_STATEMENT_TIMEOUT}'")
            conn.commit()
            yield conn
            conn.rollback()
        finally:
            conn.close()


def _jsonable(value):
    """Dates and other values a handler may return, as JSON-compatible values."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def run_worker(settings: Settings, poll_seconds: float, stop: threading.Event | None = None,
               output: Callable[[str], None] = print, max_jobs: int | None = None) -> int:
    """Run jobs until ``stop`` is set (SIGTERM/SIGINT set it when run from the main
    thread). Waits ``poll_seconds`` when idle, when another worker holds the lock and
    after a lost database connection. A running job always finishes before exit.
    Returns 0."""
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: stop.set())
    done = 0
    busy_reported = False
    output(f"worker started (poll every {poll_seconds:g}s)")
    while not stop.is_set():
        try:
            with Worker(settings) as worker:
                while not stop.is_set():
                    outcome = worker.run_next()
                    if outcome.state == "busy":
                        if not busy_reported:
                            output("another worker holds the lock; waiting")
                            busy_reported = True
                        stop.wait(poll_seconds)
                        continue
                    busy_reported = False
                    if outcome.recovered:
                        output(f"recovered {outcome.recovered} interrupted job(s)")
                    if outcome.state == "idle":
                        imported = worker.import_device_batches()
                        if imported and (imported["batches"] or imported["failed"]):
                            output(f"device sync: imported {imported['batches']} batch(es)"
                                   + (f", {imported['failed']} failed" if imported["failed"] else ""))
                            continue
                        stop.wait(poll_seconds)
                        continue
                    done += 1
                    output(f"job {outcome.job_id} {outcome.kind}: {outcome.state}"
                           + (f" ({outcome.error_code})" if outcome.error_code else ""))
                    if max_jobs is not None and done >= max_jobs:
                        stop.set()
        except (db.DatabaseUnavailable, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            output(f"database unavailable ({type(exc).__name__}); retrying in {poll_seconds:g}s")
            stop.wait(poll_seconds)
    output("worker stopped")
    return 0
