# Worker and Jobs

## 1. Responsibility

Long or privileged maintenance work runs as a job: a row in the queue `ops.jobs`, run by a
single worker process. Callers (admins in the web app, operators on the CLI) only request
jobs; they never run them. Every transition is audited.

| Part | Code | Does |
|---|---|---|
| Queue functions | `ops.*` functions in `src/db/schema/001_baseline.sql`, `002_admin_jobs.sql`, `004_wellbeing.sql` | Validate, queue, cancel, claim, finish, record results |
| Queue access | `src/backend/health_assist/operations.py` | Request, cancel, list, detail, system status; shared by web and CLI |
| Worker | `src/backend/health_assist/jobs.py` | Handler registry, `Worker`, `run_worker` loop |
| CLI | `cli/cmd_jobs.py` | `jobs` group |
| Web API | `web/routers/admin_ops.py` | `/api/admin/system-status`, `/api/admin/jobs…` |
| Web UI | `src/web/src/features/admin/operations/`, `features/admin/data/Data.tsx` | Admin › Operations, Admin › Data |
| Compose service | `worker` in `containers/compose.yaml` | Runs `health-assist jobs worker` |

When no job is queued, the worker also imports stored device sync batches
(`device_sync/importer.py`, [../reference/wellbeing.md](../reference/wellbeing.md) §2.4) and
rebuilds the days they change. That work is not a job (no queue row, no history); it uses the
worker's login and locks, and a failure pauses it for 10 minutes without stopping the worker.
Days to rebuild are kept in `device_sync.rebuild_days` until they are rebuilt, so stopping the
worker in between loses nothing. The import runs only while the database schema is the one the
worker was built for, so an old worker does not use up days that a new migration marked.

## 2. Interfaces

### 2.1 Job kinds

| Kind | Subject | Params | Handler |
|---|---|---|---|
| `database_check` | none (system job) | none | Connectivity, login, server version, database state, schema version, row counts. Fails `validation_failed` when the schema is not at the newest file. |
| `validate_clinical` | one subject, or none for all | none | `validation.validate_clinical`; fails `validation_failed` when a check fails |
| `refresh_wellbeing` | required (API and CLI default: the default subject) | `metric`: `all`, `sleep`, `weight`, `blood_pressure`, `heart_rate`, `spo2`, `activity` (Apple Health series); optional `start` and `end` (`YYYY-MM-DD`, both or neither, at most 3661 days) | `wellbeing.refresh.refresh` (§2.6) |
| `intake_extract` | none (system job) | none | `intake.worker.extract_uploads`: page text of every received intake upload (§2.7) |

`operations.REQUESTABLE_KINDS` lists the first three; `jobs.REGISTRY` also has
`intake_extract`, which only `intake.receive_upload()` and `intake.retry_extraction()` queue
(at most one queued, outside the four-job limit, so an upload is never refused for a busy
queue). The schema also accepts `import_clinical`; it cannot be requested through the web
or CLI and has no handler, so such a job fails with `not_implemented`.

### 2.2 Tables

| Table | Content | Writers |
|---|---|---|
| `ops.jobs` | `id` (UUID, the request id), `kind`, `subject_key`, `params` (JSON object), `state`, `requested_by`, `reason` (5–500 characters), `requested_at`, `started_at`, `finished_at`, `error_code` | `ops.*` functions only |
| `ops.job_events` | Append-only audit: `job_id`, `event`, `actor`, `reason`, `created_at` | `ops.*` functions only |
| `ops.job_results` | One structured result per finished job (JSON object, at most 64 KiB): counts and check outcomes, never row contents | `ops.record_job_result()` |
| `ops.lock_ids` | Advisory lock registry: `ops_queue`, `ops_worker`, the per-metric refresh locks | schema files |

States: `queued → running → succeeded | failed`, and `queued → cancelled`. Error codes:
`operation_failed`, `worker_interrupted`, `not_implemented`, `validation_failed`.

`ops.jobs` and `ops.job_events` are carried in bundles; `ops.job_results` is not
([../reference/bundle.md](../reference/bundle.md) §4).

### 2.3 Queue functions

All are `SECURITY DEFINER`; logins hold `EXECUTE` only on the ones they need.

| Function | Granted to | Does |
|---|---|---|
| `ops.request_job(id, kind, subject, params, actor, reason)` | `health_web_write` | Validates kind, subject, params and reason; takes the `ops_queue` lock; idempotent by id (identical repeat returns the existing job, a different request with the same id fails); refuses when 4 jobs are queued or running |
| `ops.cancel_job(id, actor, reason)` | `health_web_write` | Cancels a queued job; running jobs cannot be cancelled |
| `ops.recover_interrupted_jobs(actor)` | `health_stats_writer` | Marks every `running` job `failed` / `worker_interrupted` |
| `ops.start_next_job(actor, id)` | `health_stats_writer` | Claims the oldest queued job (or the given one) with `FOR UPDATE SKIP LOCKED` |
| `ops.record_job_result(id, result, actor)` | `health_stats_writer` | Stores the result of a running job |
| `ops.finish_job(id, state, error_code, actor)` | `health_stats_writer` | Sets `succeeded` or `failed` |

Each transition writes one `ops.job_events` row. Actors: `local:<OS user>` (CLI),
the principal key of the web caller, `worker:<host name>` (worker).

### 2.4 Worker

The worker connects as `health_stats_writer` and holds the session-level advisory lock
`ops.lock_id('ops_worker')` while it runs, so at most one worker is active. With the lock:

1. Recover: jobs left `running` by a crashed worker become `failed` (`worker_interrupted`;
   the event says the outcome needs operator review).
2. Claim the oldest queued job.
3. Run the handler on a second connection with `statement_timeout` 10 min.
4. Record the result and the outcome in one transaction.

A handler returns a JSON result or raises `JobFailed(error_code, result)`. Any other
exception fails the job with `operation_failed`; only the exception type is logged and
stored. A failing handler never stops the worker.

`jobs worker` loops until SIGTERM or SIGINT and always finishes the current job first. It
waits the poll interval when the queue is empty, while another worker holds the lock, and
after a lost database connection (then it reconnects). Admin › Operations shows "Job
worker running" when some session holds the `ops_worker` lock.

### 2.5 Requesting jobs

| From | How |
|---|---|
| Admin › Operations | Form with every requestable kind; job list (newest first, paged) and job detail with events, result and cancel |
| Admin › Data | Form with `refresh_wellbeing` and `validate_clinical` for the selected subject |
| Manual body-weight entry (`POST /api/wellbeing/body/measurements`, role `user`) | Queues `refresh_wellbeing` (`metric` `weight`, that day) in the same transaction (savepoint); when the queue is full the entry is still saved and the response says so |
| CLI | `jobs request` |

Web API (`web/routers/admin_ops.py`, admin only):

| Method | Path | Body / query | Answer |
|---|---|---|---|
| GET | `/api/admin/system-status` | | Database, migrations, active jobs, queue limit, worker running, kinds, backup |
| GET | `/api/admin/jobs` | `before` (job id cursor), `limit` 1–100 (25) | `{items, next_cursor}` |
| GET | `/api/admin/jobs/{id}` | | `{job, result, events, events_truncated}` (≤ 100 events) |
| POST | `/api/admin/jobs` | `{kind, params, reason, confirmed: true, request_id}`; `?subject=` | 202 new, 200 identical repeat |
| POST | `/api/admin/jobs/{id}/cancel` | `{reason}` | The cancelled job |

The subject comes only from `?subject=` (the subject switcher). The browser sends a new
`request_id` per submission. Errors: 400 `invalid_job_request`, 404 `job_not_found`,
409 `request_conflict`, 409 `queue_full`, 409 `job_not_cancellable`.

### 2.6 Stats refresh

`refresh_wellbeing` rebuilds the derived wellbeing tables of one subject
([../reference/wellbeing.md](../reference/wellbeing.md)). Per metric it takes the metric's
advisory lock, walks the range (or the full history) in batches and commits each batch on
its own, so a failure keeps the batches already done. The result lists per metric the
method, range, batches, inputs, rows written and deleted, excluded inputs by reason and
flag counts. `stats refresh` runs the same function directly, without the queue; bootstrap
uses it after a bundle load.

### 2.7 CLI

[../cli.md](../cli.md) has every option.

| Command | Login | Does |
|---|---|---|
| `jobs list` | `health_web_read` | Jobs, newest first; `--before`, `--limit` |
| `jobs show JOB_ID` | `health_web_read` | Job, events, result |
| `jobs request KIND --reason …` | `health_web_write` | Queue a job; `--subject`, `--params JSON`, `--request-id UUID` |
| `jobs cancel JOB_ID --reason …` | `health_web_write` | Cancel a queued job |
| `jobs run-next` | `health_stats_writer` | Take the lock, recover, run one job (`--job-id`), exit. Exit 1 when the job failed or another worker holds the lock. |
| `jobs worker` | `health_stats_writer` | Run jobs until stopped; `--poll-seconds` (0.1–3600), `--max-jobs N` |
| `stats refresh` | `health_stats_writer` | Refresh directly (§2.6) |


### 2.7 Intake extraction

`intake_extract` claims uploads (`intake.claim_extraction()`, oldest first, also those left
`extracting` by a crash), extracts each outside a transaction and records the pages
(`intake.record_extraction()`) or a failure code (`intake.fail_extraction()`). The fourth
claim of the same upload fails it with `extraction_error`. A failing file never fails the
job; the result is `{extracted, failed, failure_codes}`.

| Media type | Method |
|---|---|
| Markdown (`.md`) | UTF-8 text in sections of at most 30 000 characters (`markdown_text`) |
| PDF | per page the text layer (`pdftotext`); a page without text is rendered (`pdftoppm`, 2500 px) and recognized with `tesseract -l deu+eng` (`pdf_text`, `local_ocr`, `pdf_text_and_local_ocr`) |
| JPEG, PNG | EXIF rotation, RGB, at most 2500 px (Pillow), then `tesseract` (`local_ocr`) |

Untrusted bytes are parsed only in a child process (`python -I -m
health_assist.intake.extract`) with an address-space limit of 1.5 GiB, a CPU limit of 600 s,
a file-size limit and no settings or secrets in its environment; each tool call has 60 s.
Limits: 30 pages, 30 000 characters per page, 20 million pixels, no encrypted PDFs, no
animated images. Failure codes: `unsupported_file`, `encrypted_pdf`, `too_many_pages`,
`unreadable`, `too_much_text`, `extraction_error`. The worker container has 1 GB of memory
and a 128 MB `/tmp` for this.
## 3. Configuration

| Setting | Use |
|---|---|
| `HEALTH_WORKER_POLL_SECONDS` | Wait between queue checks (default 5); `--poll-seconds` overrides it |
| `HEALTH_DB_STATS_WRITER_PASSWORD_FILE` | Password of `health_stats_writer` |
| `HEALTH_DB_HOST`, `HEALTH_DB_PORT`, `HEALTH_DB_NAME` | Database |

Details: [../configuration.md](../configuration.md).

Compose service `worker` (`containers/compose.yaml`): command `jobs worker`, Compose
secret `postgres_stats_writer_password` only, network `database` only (no internet, no
proxy), the hardened app settings (read-only root, no capabilities, no new privileges,
512 MB, 1 CPU). `HEALTH_WORKER_POLL_SECONDS` passes through from `.env`.
`stop_grace_period` is 120 s so a running job can finish; a job cut off anyway is marked
`worker_interrupted` by the next worker. The service has no `depends_on`: it waits for the
database itself.

## 4. How to Run and Test It

```sh
# host, repository root
docker compose ps worker
docker compose logs worker
docker compose run --rm tools jobs request database_check --reason 'after restore'
docker compose run --rm tools jobs list
docker compose run --rm tools jobs show <job id>
```

Expected: within a few poll intervals the job is `succeeded`. Log lines start with a UTC time
stamp (`2026/12/24 18:00:52 INFO health_assist.jobs: …`); `refresh_wellbeing` jobs and the
device sync import log one line per batch (metric names, days, counts, durations; never values). Without a running worker,
`docker compose run --rm tools jobs run-next` runs one queued job.

```sh
# host, repository root
bash tests/backend/run_backend_tests.sh -k 'job or worker or system_status'   # pytest args; default: all backend tests
bash tests/deploy/run_deploy_test.sh
```

| Test | Covers |
|---|---|
| `tests/backend/test_admin_db.py` | System status and worker detection, idempotent requests and conflicts, queue limit and cancel rules, worker results and events, recovery of interrupted jobs, busy worker refused, worker loop stops on SIGTERM, `jobs` CLI |
| `tests/backend/test_admin_unit.py` | Strict job request body, registry equals requestable and schema kinds, `refresh_wellbeing` parameter checks, admin-only routes |
| `tests/backend/test_wellbeing_db.py` | `refresh_wellbeing` runs in the worker |
| `tests/deploy/run_deploy_test.sh` | The real `worker` service runs a `database_check` job |

## 5. Limits and Known Gaps

- One worker, one job at a time; at most 4 jobs queued or running.
- Running jobs cannot be cancelled; stopping the worker cuts them off as
  `worker_interrupted`.
- No scheduled or recurring jobs; backups run from the host crontab
  ([bundles-and-backups.md](bundles-and-backups.md)).
- `import_clinical` is in the schema but has no handler and cannot be requested.
- No retry: a failed job stays failed; request a new one.
- The web UI does not refresh job state by itself; reload to see progress.
