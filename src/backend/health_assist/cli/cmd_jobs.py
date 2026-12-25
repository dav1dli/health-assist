"""``jobs`` group: the operator job queue (``ops.jobs``) and the worker.

Requests and cancellations use ``health_web_write`` and the same SQL functions as the web
app (actor ``local:<os user>``); lists use ``health_web_read``; the worker commands
connect as ``health_stats_writer`` (health_assist/jobs.py).
"""

from __future__ import annotations

import argparse
import json
import uuid

from .. import db, jobs, operations
from .actor import local_actor
from .registry import CliError, Command


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a job id (UUID): {value!r}") from None


def _limit(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        parsed = 0
    if not 1 <= parsed <= operations.JOB_PAGE_MAX:
        raise argparse.ArgumentTypeError(f"limit must be 1-{operations.JOB_PAGE_MAX}: {value!r}")
    return parsed


def _params(value: str) -> dict:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        raise argparse.ArgumentTypeError("--params must be a JSON object") from None
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("--params must be a JSON object")
    return parsed


def _poll(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        parsed = 0
    if not 0.1 <= parsed <= 3600:
        raise argparse.ArgumentTypeError(f"poll interval must be 0.1-3600 seconds: {value!r}")
    return parsed


def _job_error(exc: operations.JobError) -> CliError:
    return CliError({
        "job_not_found": "no such job",
        "invalid_job_request": "the request is not valid for this job kind (subject, parameters or reason)",
        "request_conflict": "this request id was already used for a different request",
        "queue_full": f"the queue is full ({operations.QUEUE_LIMIT} jobs queued or running); try again later",
        "job_not_cancellable": "only queued jobs can be cancelled",
    }[exc.code])


def _when(value) -> str:
    return value.isoformat(timespec="seconds") if value else "-"


def print_jobs(rows) -> None:
    print(f"{'ID':<36} {'KIND':<18} {'STATE':<10} {'SUBJECT':<12} {'REQUESTED':<25} ERROR")
    for row in rows:
        print(f"{row['id']:<36} {row['kind']:<18} {row['state']:<10} {row['subject_key'] or '(all)':<12} "
              f"{_when(row['requested_at']):<25} {row['error_code'] or ''}")


def _list(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-jobs") as conn:
        try:
            page = operations.list_jobs(conn, args.before, args.limit)
        except operations.JobError as exc:
            raise _job_error(exc) from None
    print_jobs(page["items"])
    if page["next_cursor"]:
        print(f"more: health-assist jobs list --before {page['next_cursor']}")
    return 0


def _show(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-jobs") as conn:
        try:
            detail = operations.job_detail(conn, args.job_id)
        except operations.JobError as exc:
            raise _job_error(exc) from None
    job = detail["job"]
    print(f"job:          {job['id']}")
    print(f"kind:         {job['kind']}")
    print(f"subject:      {job['subject_key'] or '(all / system)'}")
    print(f"params:       {json.dumps(job['params'], sort_keys=True)}")
    print(f"state:        {job['state']}" + (f" ({job['error_code']})" if job['error_code'] else ""))
    print(f"requested:    {_when(job['requested_at'])} by {job['requested_by']}")
    print(f"reason:       {job['reason']}")
    print(f"started:      {_when(job['started_at'])}")
    print(f"finished:     {_when(job['finished_at'])}")
    print("events:")
    for event in detail["events"]:
        print(f"  {_when(event['created_at'])}  {event['event']:<10} {event['actor']}: {event['reason']}")
    if detail["events_truncated"]:
        print("  (more events not shown)")
    if detail["result"] is not None:
        print("result:")
        print(json.dumps(detail["result"]["result"], indent=2, sort_keys=True))
    return 0


def _request(args, settings) -> int:
    request_id = args.request_id or uuid.uuid4()
    with db.connect(settings, "web_write", application="cli-jobs") as conn:
        subject = args.subject
        if args.kind == "refresh_wellbeing" and subject is None:
            row = conn.execute("SELECT subject_key FROM health.subjects WHERE is_default").fetchone()
            subject = row["subject_key"] if row else None
        try:
            job, created = operations.request_job(conn, request_id, args.kind, subject, args.params, args.reason,
                                                  local_actor())
        except operations.JobError as exc:
            raise _job_error(exc) from None
    print_jobs([job])
    print("queued" if created else "already requested (same request id); nothing changed")
    return 0


def _cancel(args, settings) -> int:
    with db.connect(settings, "web_write", application="cli-jobs") as conn:
        try:
            job = operations.cancel_job(conn, args.job_id, args.reason, local_actor())
        except operations.JobError as exc:
            raise _job_error(exc) from None
    print_jobs([job])
    return 0


def _run_next(args, settings) -> int:
    with jobs.Worker(settings) as worker:
        outcome = worker.run_next(args.job_id)
    if outcome.recovered:
        print(f"recovered {outcome.recovered} interrupted job(s) (marked failed: worker_interrupted)")
    if outcome.state == "idle":
        print("idle: no queued job" + (" with that id" if args.job_id else ""))
        return 0
    if outcome.state == "busy":
        print("busy: another worker holds the worker lock")
        return 1
    print(f"job {outcome.job_id} {outcome.kind}: {outcome.state}"
          + (f" ({outcome.error_code})" if outcome.error_code else ""))
    return 0 if outcome.state == "succeeded" else 1


def _worker(args, settings) -> int:
    poll = args.poll_seconds if args.poll_seconds is not None else settings.worker_poll_seconds
    return jobs.run_worker(settings, poll, max_jobs=args.max_jobs)


def _list_arguments(parser):
    parser.add_argument("--before", type=_uuid, metavar="JOB_ID", help="show jobs requested before this job")
    parser.add_argument("--limit", type=_limit, default=operations.JOB_PAGE_DEFAULT, help="page size (1-100)")


def _job_id(parser):
    parser.add_argument("job_id", type=_uuid, help="job id (UUID)")


def _request_arguments(parser):
    parser.add_argument("kind", choices=operations.REQUESTABLE_KINDS, help="job kind")
    parser.add_argument("--reason", required=True, help="why the job is needed (5-500 characters; audited)")
    parser.add_argument("--subject", metavar="KEY",
                        help="subject (database_check: none; validate_clinical: default all subjects; "
                             "refresh_wellbeing: default the default subject)")
    parser.add_argument("--params", type=_params, default={}, metavar="JSON",
                        help='job parameters as a JSON object, e.g. \'{"metric": "all"}\' for refresh_wellbeing')
    parser.add_argument("--request-id", type=_uuid, metavar="UUID",
                        help="idempotency key: repeating a request with the same id does not queue it twice "
                             "(default: a new random id)")


def _cancel_arguments(parser):
    _job_id(parser)
    parser.add_argument("--reason", required=True, help="why the job is cancelled (5-500 characters; audited)")


def _run_next_arguments(parser):
    parser.add_argument("--job-id", type=_uuid, metavar="UUID", help="run only this queued job (default: the oldest)")


def _worker_arguments(parser):
    parser.add_argument("--poll-seconds", type=_poll, metavar="SECONDS",
                        help="wait between queue checks when idle (default: HEALTH_WORKER_POLL_SECONDS)")
    parser.add_argument("--max-jobs", type=int, metavar="N", help="stop after running N jobs (default: run until "
                                                                   "stopped)")


_KINDS = ("Kinds: database_check (connectivity, schema state, counts), validate_clinical (generic structural "
          "checks, see `db check`), refresh_wellbeing (rebuild derived wellbeing stats of a subject; params metric "
          "all|sleep|weight|blood_pressure|heart_rate|spo2|activity and optional start/end; see `stats refresh`).")

COMMANDS = (
    Command(
        group="jobs", name="list",
        summary="List jobs, newest first.",
        description="Prints id, kind, state, subject, request time and error code of each job in ops.jobs, "
                    "25 per page; --before pages further.",
        login="health_web_read", changes_data=False,
        examples=("health-assist jobs list", "health-assist jobs list --limit 100"),
        arguments=_list_arguments, run=_list,
    ),
    Command(
        group="jobs", name="show",
        summary="Show one job with its audit events and result.",
        description="Prints the job, its transitions from ops.job_events (who, when, why) and the result the "
                    "worker recorded (counts and check outcomes; never row contents).",
        login="health_web_read", changes_data=False,
        examples=("health-assist jobs show 7b0c6a52-3f1e-4f2a-9d43-2f0d1f7a8e10",),
        arguments=_job_id, run=_show,
    ),
    Command(
        group="jobs", name="request",
        summary="Queue a job for the worker.",
        description="Queues a job through ops.request_job() with the actor local:<operating-system user>. At most "
                    "4 jobs may be queued or running. The request is idempotent by --request-id. The worker "
                    "(`jobs worker` or `jobs run-next`) runs it. " + _KINDS,
        login="health_web_write", changes_data=True,
        examples=("health-assist jobs request database_check --reason 'after restore'",
                  "health-assist jobs request validate_clinical --subject default --reason 'monthly check'"),
        arguments=_request_arguments, run=_request,
    ),
    Command(
        group="jobs", name="cancel",
        summary="Cancel a queued job (running jobs cannot be cancelled).",
        description="Cancels through ops.cancel_job(); the reason is audited in ops.job_events.",
        login="health_web_write", changes_data=True,
        examples=("health-assist jobs cancel 7b0c6a52-3f1e-4f2a-9d43-2f0d1f7a8e10 --reason 'requested twice'",),
        arguments=_cancel_arguments, run=_cancel,
    ),
    Command(
        group="jobs", name="run-next",
        summary="Run the oldest queued job (or one given job) and exit.",
        description="Takes the worker lock (refuses with exit 1 when another worker holds it), marks jobs left "
                    "running by a crashed worker as failed (worker_interrupted), runs one queued job and "
                    "records its result. Exit status 0 when the job succeeded or nothing was queued, 1 when it "
                    "failed. " + _KINDS,
        login="health_stats_writer", changes_data=True,
        examples=("health-assist jobs run-next", "health-assist jobs run-next --job-id 7b0c6a52-3f1e-4f2a-9d43-2f0d1f7a8e10"),
        arguments=_run_next_arguments, run=_run_next,
    ),
    Command(
        group="jobs", name="worker",
        summary="Run queued jobs until stopped (SIGTERM or Ctrl-C).",
        description="Loops: holds the worker lock, runs queued jobs one at a time, waits the poll interval when "
                    "the queue is empty. Another worker holding the lock or a lost database connection is waited "
                    "out. SIGTERM/SIGINT stop it after the current job.",
        login="health_stats_writer", changes_data=True,
        examples=("health-assist jobs worker", "health-assist jobs worker --poll-seconds 2"),
        arguments=_worker_arguments, run=_worker,
    ),
)
