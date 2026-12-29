# Data Model

This file describes the PostgreSQL data model: schemas, tables, views, functions, database
logins and grants, and the invariants the schema enforces. The schema is the result of the
numbered files in `src/db/schema/` (§10). Logins come from `src/db/roles.sql`. How the
database runs is in [../components/database.md](../components/database.md). Clinical and
wellbeing rules are in [clinical.md](clinical.md) and [wellbeing.md](wellbeing.md). The
bundle format is in [bundle.md](bundle.md).

## 1. Conventions

- `health_migrator` owns every schema and object. Other logins get only explicit grants.
- `SECURITY DEFINER` functions set `search_path = pg_catalog, <schema>`, validate every
  argument and raise SQLSTATE `22023` on invalid input. `EXECUTE` is revoked from `PUBLIC`
  and granted per function.
- Subject-owned tables carry `subject_key`. Child tables use composite foreign keys
  `(parent_id, subject_key)`, so a row cannot point at a parent of another subject (§6).
- Every foreign-key column set is the leading part of an index.
- Every JSONB column has a `jsonb_typeof` check and an `octet_length` bound (§8).
- Actor and audit columns hold 1–320 characters: `google:<email>` or `local:<user>`.
- Hashes are 64 lower-case hex characters (`^[a-f0-9]{64}$`).
- Writes that must not interleave take an advisory lock whose id comes from `ops.lock_ids`.

## 2. Schemas

| Schema | Contents |
|---|---|
| `health` | Subjects, import runs, source files and records, observations and their provenance, quality issues, documents, filed intake results, deletion receipts, `schema_migrations` |
| `intake` | Uploaded originals, extraction proposals, review decisions, chat review cards and intents. Kept for existing data; no write path exists. |
| `assay` | Reviewed mappings from intake lab result lines to canonical metrics. Global definitions (no subject column). |
| `profile` | Per-subject, append-only, revisioned profile: birth date, height, activity goals |
| `wellbeing` | Derived daily stats (sleep, weight, blood pressure, heart rate, resting heart rate, SpO2) and primary activity data |
| `access` | Web principals and their audit |
| `device_sync` | Phone sync (PulsHealth): settings, paired connections, their audit, received batches (014) |
| `ops` | Advisory lock registry, job queue, job audit and results, backup history |
| `public` | Unused. All privileges are revoked from `PUBLIC`. |

## 3. Tables

Keys: PK primary key, UQ unique, FK foreign key. "Same subject" means a composite FK on
`(id, subject_key)`.

### 3.1 `health`: subjects and evidence

| Table | Purpose and key columns | Keys and constraints |
|---|---|---|
| `schema_migrations` | One row per applied schema file: `version` (file stem), `sha256` (file checksum), `applied_at` | PK `version` (`NNN_name`) |
| `subjects` | People whose data is stored: `subject_key`, `display_name`, `is_default`, `home_timezone`, created/updated by and at | PK slug `^[a-z0-9][a-z0-9_-]{0,62}$`; exactly one default (§6); `home_timezone` must be an IANA name (trigger) |
| `import_runs` | One import execution: `status` (`running`, `completed`, `failed`), `summary` JSONB object | FK subject; `completed_at >= started_at` |
| `source_files` | One imported file: `path`, `sha256`, `bytes`, `kind` (the source's own label, verbatim), `evidence_domain`, `ingest_source`, `source_status`, `duplicate_of`, `source_error`, `record_count`, optional `import_run_id` | UQ (`subject_key`, `path`); FK import run, same subject |
| `source_records` | One raw record in a file: `record_key`, `record_hash`, `type_code`, `device_code`, `source_code`, `source_version`, time fields (§5.4), `payload`, `record_index`, `native_id`, `record_version`, `start/end_epoch_ms` | UQ (`source_file_id`, `record_key`); partial UQ (`source_file_id`, `record_index`); FK file, same subject; end not before start |
| `observations` | One normalized value: `semantic_key`, `metric`, `value_num` or `value_text`, `qualifier`, `unit`, `raw_unit`, `unit_status`, `origin`, `quality_status`, `reference_text`, time fields, `is_preferred`, `device_code`, `source_code`, `flags`, `evidence_domain`, `ingest_source`, `series_key`, `version` | UQ (`subject_key`, `semantic_key`); `metric` matches `^[a-z][a-z0-9_.]*$`; a value is present; no NaN or infinity; a date or an instant is present; enumerations in §5 |
| `observation_sources` | Provenance: observation to source record, many-to-many | PK (`observation_id`, `record_id`); both FKs same subject |
| `quality_issues` | Import diagnostics: `issue_key` hash, `code`, `detail` JSONB, optional file and record, domain, ingest source | PK `issue_key`; FKs same subject |
| `documents` | Filed document text for one source file: `kind`, `content` (≤ 10 MiB), `trust_note` | UQ `source_file_id`; FK file, same subject |

View `health.exact_observations` is the only source for pooled clinical summaries. It has an
explicit column list. It returns observations that are `evidence_domain='clinical'`,
`qualifier='='`, numeric, `is_preferred`, `quality_status='valid'`,
`unit_status='confirmed'` and `origin IN ('clinical','device','manual')`.

Subject functions (`SECURITY DEFINER`, lock `subjects`):

| Function | Effect |
|---|---|
| `health.create_subject(key, display_name, home_timezone, actor)` | Adds a non-default subject. `home_timezone` defaults to `UTC`. |
| `health.update_subject(key, display_name, home_timezone, actor)` | Changes name and/or time zone. NULL keeps a value. |
| `health.set_default_subject(key, actor)` | Makes the subject the default and clears the previous default in the same transaction. |

### 3.2 `health`: filed intake results and deletion receipts

| Table | Purpose and key columns | Keys and constraints |
|---|---|---|
| `accepted_intakes` | Snapshot of an accepted proposal: `revision`, `proposal_sha256`, `decision_id`, filed `source_file_id`, `payload` | PK `document_id`; UQ `source_file_id`, `decision_id`; FKs to upload, proposal revision, decision and source file, same subject |
| `medication_orders` | Prescribed drug lines: drug, strength, dose, route, schedule, dates, `indication_text`, `indication_source` (`explicit_document`, `patient_reported`, `not_documented`), `evidence` | FK accepted intake; end date not before start date |
| `pharmacy_sales` | Receipt header: date, pharmacy, `currency` (ISO 4217), `currency_source` (`explicit_document`, `default_eur`, `ambiguous_symbol`), `total_price` | PK `document_id`; FK accepted intake; bounded numerics |
| `pharmacy_items` | Receipt lines: product, quantity, unit price, line total | FK sale; bounded numerics |
| `intake_laboratory_results` | Lab lines as written (not normalized): `test_name`, `result_text`, `unit`, `reference_text`, `specimen`, `method`, `laboratory`, `accession`, `collection_date` | FK accepted intake |
| `document_deletions` | Deletion receipt (tombstone): upload id, `filed_document_id`, `source_file_id`, `source_sha256`, `deleted_by`, `reason` (5–500 characters) | PK `document_id`; UQ filed document and source file; FKs same subject |

`health.delete_filed_document(subject, document_id, expected_source, expected_revision,
expected_proposal, expected_accepted, confirmed_filename, actor, reason)` is the only writer
of `document_deletions`. It takes lock `clinical_filing`. It accepts only a clinical,
`reviewed_medical` file under `intake/` that has no source records. The caller's snapshot
(source hash, file name, latest revision, proposal hash, accepted flag) must still match;
otherwise it raises `40001`. A repeated call returns true without a new receipt. Rows are
never physically deleted; reads exclude documents that have a receipt.

### 3.3 `intake`

| Table | Purpose and key columns | Keys and constraints |
|---|---|---|
| `documents` | Uploaded original: `sha256`, `filename`, `media_type` (PDF, JPEG, PNG, Markdown), `original` BYTEA (1 B–10 MiB), `pages` (1–30), `extraction_method` | PK uuid; UQ (`subject_key`, `sha256`) |
| `proposals` | Extraction proposal per revision: `sha256`, `payload` (≤ 256 KiB) | PK (`document_id`, `revision`); UQ (`document_id`, `sha256`) |
| `decisions` | `accept`, `reject`, `defer` or `correct` with `reviewer`, `reason`, `clarifications_acknowledged`, `proposal_sha256` | FK proposal revision, same subject |
| `review_cards` | Chat review card bound to proposal and source hashes and a chat user id; expires 30 minutes after creation by default | FK proposal revision |
| `review_intents` | Accept or reject tap on a card | UQ `card_id` |
| `uploads` | A received original until extraction: `sha256` (computed by the database), `filename` (no path), `media_type`, `bytes`, `original` (NULL once extracted), `channel` (`web`, `telegram`, `cli`), `uploaded_by`, `status` (`received`, `extracting`, `extracted`, `failed`), `attempts`, `failure_code` | PK uuid (= the `documents` id after extraction); UQ (`subject_key`, `sha256`) |
| `draft_requests` | Request for the agent to draft (`base_revision` NULL) or revise a proposal: `note` (≤ 1000), `requested_by`, `channel`, `consent_at`, `status` (`requested`, `claimed`, `proposed`, `failed`, `cancelled`, `superseded`), `claimed_by`, `lease_until` (20 min), `attempts` (≤ 3), `result_revision`, `failure_code` | PK uuid; FK upload, base and result revision; one open request per upload (partial UQ) |
| `events` | Audit of intake actions: `event`, `revision`, `actor`, `detail` (codes and counts, ≤ 4 KiB) | `document_id` names an upload (no FK) |
| `draft_answers` | (013) The requester's answer to an open question of the base revision: `request_id`, `position` (1–20), `question` (the clarification text exactly as in the base proposal), `answer` (≤ 1000; a person statement, not evidence) | PK (`request_id`, `position`); UQ (`request_id`, `question`); FK request |
| `transcriptions` | Page texts next to the OCR, versioned: `pages` (one per OCR page), `source` (`model_image`: read from the page image by the agent's model, with `model` and `request_id`; `person`: written or corrected in the web), `actor` | PK (`document_id`, `version`); FK upload, request |

Functions (`SECURITY DEFINER`, lock `clinical_filing`; a stale hash raises `40001`, a
refused action `22023`, a second open draft request `23505`):

| Function | Login | Effect |
|---|---|---|
| `intake.receive_upload(id, subject, filename, media_type, original, channel, actor)` | `health_web_write` | Stores an upload and queues `intake_extract`; the same bytes return the existing upload or retained document (`duplicate`) |
| `intake.retry_extraction(id, subject, actor)` | `health_web_write` | A failed upload back to `received` |
| `intake.claim_extraction(actor)`, `record_extraction(id, pages, method, actor)`, `fail_extraction(id, code, actor)` | `health_stats_writer` | Worker side; recording moves the bytes into `intake.documents` |
| `intake.request_draft(id, document, subject, expected_source, base_revision, note, channel, actor)`, `cancel_draft(id, subject, actor)` | `health_web_write` | Draft request (idempotent by id); a base must be the latest revision |
| `intake.claim_draft(id, actor)`, `fail_draft(id, code, actor)` | `health_intake_agent` (009) | Agent side: claim with a lease; close without a proposal |
| `intake.add_proposal(document, subject, expected_source, expected_revision, payload, sha256, request_id, actor)` | `health_web_write` | Next revision; with `request_id` completes the claimant's request, without supersedes an open request; repeating the latest payload is a no-op |
| `intake.decide(document, subject, expected_source, expected_revision, expected_proposal, decision, reason, acknowledge_clarifications, actor)` | `health_web_write` | `accept`, `reject` or `defer` the latest revision; accept files it (clinical.md §9) |
| `intake.file_unverified(document, subject, expected_source, actor)` | `health_web_write` | Files the page text as `unverified_document` (idempotent) |
| `intake.correct_transcription(document, subject, expected_source, expected_version, pages, actor)` | `health_web_write` | A person's transcription version (009); `latest_transcription(document)` |
| `intake.agent_transcribe(request, pages, model, actor)`, `agent_propose(request, expected_revision, payload, sha256, actor)` | `health_intake_agent` | Bound to the agent's claimed, unexpired request (009). `add_proposal` refuses a payload naming a `transcription_version` that is not current; `decide` refuses to accept such a proposal and files the current transcription with the document text |
| `intake.chat_upload(chat_user, id, filename, media_type, original, consent)`, `create_review_card(chat_user, document)`, `record_review_intent(chat_user, card, choice)` | `health_intake_agent` (010) | Telegram, resolved through an active `access.chat_links` row (subject, acts-as identity); a choice is recorded on the card's exact revision and decides nothing |
| `intake.agent_request_revision(document, note, actor)` | `health_intake_agent` (010) | Chat dialog: a revision request with the person's note, only for an upload that already had a (consented) draft request |
| `intake.discard_upload(document, subject, expected_source, reason, actor)`, `reopen_upload(document, subject, actor)` | `health_web_write` | Take an upload that is neither accepted nor filed out of the process and back (008); `is_discarded(document)` (also `health_web_read`) reads the state from the latest `discarded`/`reopened` event |

`access.chat_links` (010): a Telegram user id (`chat_user_id`) linked to one `subject_key` and the
web identity it `acts_as` in the intake audit (`google:<email>` of an enabled user or admin of
the subject, or `local:<name>`); `created_by`, `created_at`, `revoked_by`, `revoked_at`. One
active link per Telegram user; relinking revokes the old one. Written only by
`access.link_chat()` / `unlink_chat()` (`health_web_write`, CLI `access link-telegram`).

### 3.4 `assay`

| Object | Purpose | Keys and constraints |
|---|---|---|
| `mapping_versions` | Proposed mapping payload (≤ 20000 bytes) citing one evidence lab result | PK (`mapping_id`, `version`); UQ (`mapping_id`, `proposal_sha256`) |
| `mapping_decisions` | `approve` or `reject` per version | PK (`mapping_id`, `version`); FK version and hash |
| `mapping_revocations` | Revokes a decided version | PK (`mapping_id`, `version`) |
| `result_applications` | Applies an approved version to one lab result, bound to `result_sha256` | PK uuid; UQ (`result_id`, `mapping_id`, `version`) |
| `application_revocations` | Revokes one application | PK `application_id` |
| view `active_applications` | Approved, unrevoked applications whose result and mapping evidence do not belong to a deleted document; `subject_key` is the result's subject | — |

Reason columns hold 5–2000 characters after trimming. No write function exists.

### 3.5 `profile`

| Table | Columns | Write function |
|---|---|---|
| `entries` | `revision`, `kind` (`birth_date`, `height`), `birth_date`, `height_cm` (0–500, NULL clears), `effective_date` (height only), `recorded_by` | `profile.add_entry(subject, kind, birth_date, height_cm, effective_date, expected_revision, actor)` |
| `activity_goal_entries` | `revision`, `move_kcal` (1–10000), `steps` (1–100000), `recorded_by` | `profile.add_activity_goals(subject, move_kcal, steps, expected_revision, actor)` |

Rules:
- Tables are append-only. The current value is the latest revision. Height uses the latest
  `effective_date <= day`, then the latest revision.
- Write functions are `SECURITY DEFINER` and take a per-table lock. `expected_revision` must
  equal the subject's current maximum revision for that table.
- Result: `('invalid', NULL)`, `('conflict', current_revision)` or `('saved', new_revision)`.
- Dates lie between 1900-01-01 and today. Height has at most two decimals.
- Muscle mass is not a profile attribute. It is a wellbeing observation
  (`body_composition.muscle_mass`), entered with `wellbeing.add_body_measurement()`.

### 3.6 `wellbeing`: derived tables

The stats refresh (`stats refresh`, job `refresh_wellbeing`) rebuilds these tables from
`health.observations`. They are never carried in bundles. Shared columns: `day`,
`source_key`, `method_version`, `device_code`, `source_code`, `flags`, `refreshed_at`.
Rules are in §5.5.

| Table | Purpose and key columns | PK and integrity |
|---|---|---|
| `sleep_days` | Per-night totals per series (`day` = local wake day): `sleep_ms`, `session_ms`, `covered_ms`, `awake_ms`, `nap_ms`, `unknown_ms`, `session_count`, `conflict_count`, `awakening_count`, `boundary_variant_count`; night timing `sleep_onset_at`, `final_wake_at`, `stage_coverage` (percent, one decimal, truncated), `main_session`, `utc_offset_minutes` | (subject, day, source, method); `covered_ms <= session_ms`; `sleep_ms <= covered_ms`; onset and wake both set or both NULL, wake after onset, offset set with onset; when `stage_coverage` is set: no `partial` flag, and `low_coverage` exactly when coverage < 80 |
| `sleep_sessions` | Accepted sessions of a night: `ordinal`, `start_at`, `end_at`, `utc_offset_minutes`, `offset_assumed` | day PK + `ordinal` |
| `sleep_intervals` | Stage intervals (`deep`, `light`, `dream`, `awake`, `nap`, `unknown`), optional `session_ordinal` | day PK + `ordinal`; trigger: inside its session, same offset |
| `sleep_session_observations` | Session to `sleep.session` observation | trigger: wellbeing observation of the same device and source that starts with the session and ends within it |
| `sleep_interval_observations` | Interval to observation, `role` `stage` (`sleep.stage`) or `session` (`sleep.session`) | trigger: wellbeing observation of that metric |
| `weight_days` | Latest body weight per day per series: `value_num` (kg), `observation_id`, `sample_count`, `unit`, `raw_unit`, `unit_basis`, `source_type`, `ingest_source` | (subject, day, source, method); `unit='kg'`; `observation_id` is NULL exactly when flag `tie_averaged` is set; trigger: wellbeing `body_weight` |
| `weight_samples` | Every weight sample of the day: `observation_id`, `measured_at`, `value_num` | day PK + `observation_id`; same trigger |
| `bp_measurements` | Paired reading: `systolic`, `diastolic` (mmHg), their observation ids, raw units, bases and origins; optional pulse (`pulse_metric` `ecg.mean_heart_rate`, `heart_rate.resting` or `heart_rate.dynamic`, bpm); `measured_at`, `utc_offset_minutes`, `offset_assumed` | (subject, day, source, method, `pair_key`); `0 < diastolic < systolic`; pulse columns all set or all NULL; trigger: both values from the same wellbeing record with matching values, pulse from the same record |
| `heart_rate_days` | Daily `minimum`, `maximum`, `value_sum`, `sample_count`, `excluded_count` (bpm); mean = sum / count at read time | (subject, day, source, method); `unit='bpm'` |
| `resting_heart_rate_days` | Latest resting heart rate of the day: `value_num`, `observation_id`, `measured_at`, `utc_offset_minutes`, `sample_count` | (subject, day, source, method); `unit='bpm'`; trigger: preferred, valid wellbeing `heart_rate.resting` with the same value |
| `spo2_days` | Daily SpO2 `minimum`, `maximum`, `value_sum`, `sample_count`, `excluded_count` | (subject, day, source, method); `unit='%'`; maximum ≤ 100 |

Child tables cascade on delete from their day row. The samples behind a heart-rate or SpO2 day
are not copied: the day chart derives them from the observations.

`wellbeing.samples(subject, metrics, from, to)` returns the wellbeing observations of a time range
(`from` inclusive, `to` exclusive; NULL metrics: all; `-infinity`/`infinity`: open). Heart rate,
SpO2, sleep, steps, energy and exercise samples are read only through it, because their old days
will be packed ([../spec/wellbeing-storage.md](../spec/wellbeing-storage.md)). It runs with the
caller's rights and is written so that the planner inlines it.

### 3.7 `wellbeing`: primary activity tables

Activity data is primary. It was imported from device bundles and cannot be recomputed from
observations, so bundles carry it. Its evidence rows are `health.source_files` and
`source_records` in the wellbeing domain.

| Table | Purpose and key columns | PK and integrity |
|---|---|---|
| `activity_sources` | One series: `device_code`, `source_code`, `method_version`, `unit_basis` | (subject, `source_key`) |
| `activity_days` | Daily `metric` (`move` kcal, `exercise` min, `steps` count): `value_num` or `unavailable_reason`, `flags` | (subject, source, day, metric); fixed metric/unit pairs; steps integral; value or reason required |
| `activity_day_evidence` | Day to source record | trigger: wellbeing record of the same subject |
| `activity_hours` | Hourly values: `start_at`, `end_at`, `utc_offset_minutes`, `offset_assumed`, `value_num`, `record_id`, `method_version` | (subject, source, method, day, metric, `start_at`); at most one hour; local start aligned to the hour and on `day`; trigger on record |
| `activity_hour_evidence` | Hour to source record | trigger |
| `activity_workouts` | Workout: `activity` (any snake_case type; exports use `walking`, `running`, `cycling`, `swimming`, `rowing`, `unclassified`), duration, kcal, steps, distance, average pulse, `raw_values` (source summary with source units) | (subject, source, `workout_key`); local start date = `day`; trigger on record |
| `activity_workout_evidence` | Workout to source record | trigger |
| `workout_heart_rate` | Per-workout heart-rate curve: `source_lines` and `samples` JSONB arrays, `excluded_count` | (subject, source, workout, method); trigger: the record is evidence of the workout |
| `activity_imports`, `activity_hour_imports`, `workout_heart_rate_imports` | One row per imported bundle: `bundle_sha256`, `counts` | (subject, `bundle_sha256`) |

All activity child tables cascade on delete from their parent.

### 3.8 `access`

| Table | Purpose and key columns | Keys and constraints |
|---|---|---|
| `principals` | Web identity: `auth_method`, `identity`, `role`, `subject_key`, `enabled`, created/updated by and at | §9 |
| `principal_events` | Append-only audit: `event` (`created`, `updated`), resulting `role`, `subject_key`, `enabled`, `actor` | FK principal |

### 3.9 `device_sync` (014)

| Table | Purpose and key columns | Keys and constraints |
|---|---|---|
| `settings` | One row (`id` = 1): `public_url` phones upload to, `tier` (`free`, `full`), updated by and at | `public_url` matches `^https?://`, no trailing slash, ≤ 300 |
| `connections` | One paired phone: `subject_key`, `label`, `app` (`pulshealth`), `user_id` (UUID, the app's `X-User-ID`), `token_sha256`, `token_hint` (last 4 characters), `token_created_at`, created and revoked by and at, `last_seen_at` | UQ `user_id`; UQ `token_sha256` (64 hex); FK subject. Never deleted; revoked instead |
| `connection_events` | Append-only audit: `event` (`created`, `token_regenerated`, `revoked`), `actor`, time | FK connection |
| `batches` | One received batch, verbatim: `batch_id`, `received_at`, `reason`, `wake_trigger`, `client_version`, `line_counts` and `type_counts` (JSONB, counts only), `body_gzip`, `body_sha256` (of the decoded NDJSON), `body_bytes` | UQ (`connection_id`, `batch_id`); FK (connection, subject) |

Functions (`SECURITY DEFINER`):

| Function | Caller | Effect |
|---|---|---|
| `set_settings(public_url, tier, actor)` | `health_web_write` | Upserts the one row |
| `create_connection(subject, label, user_id, token_sha256, hint, actor)` | `health_web_write` | New connection and its `created` event |
| `regenerate_token(id, token_sha256, hint, actor)`, `revoke_connection(id, actor)` | `health_web_write` | Only for an active connection (else `22023`); each writes its event |
| `authenticate(token_sha256, user_id)` | `health_device_ingest` | `status` `ok`, `unauthorized` (unknown or revoked token) or `wrong_user`; `ok` sets `last_seen_at` |
| `store_batch(token_sha256, user_id, batch_id, …)` | `health_device_ingest` | `stored`, `replay` (batch id already stored), `unauthorized` or `wrong_user` |
| `import_batch(batch, records, deletions, actor)` (015) | `health_stats_writer` | Stores one batch's normalized samples as a source file, records and wellbeing observations (`apple_health_sync`), marks replaced versions and deleted samples not preferred, records the import; `already_imported` the second time ([wellbeing.md](wellbeing.md) §2.4) |
| `fail_batch(batch, error_code, actor)` (015) | `health_stats_writer` | Records a batch that cannot be imported |

`batch_imports` (015): one row per batch once imported (`status` `imported` with its
`source_file_id` and `counts`) or failed for good (`error_code`).
`rebuild_days` (016): subject, target (a refresh metric), day and `marked_at`; written by
`import_batch()`, removed by the worker once the day is rebuilt.

### 3.10 `ops`

| Object | Purpose | Notes |
|---|---|---|
| `lock_ids` | Advisory lock registry: `name`, `lock_id`, `purpose` | UQ `lock_id`. `ops.lock_id(name)` raises for an unknown name. |
| `jobs` | Job queue: `kind`, `subject_key` (NULL = system job), `params`, `state`, `requested_by`, `reason` (5–500), times, `error_code` | `error_code` (`operation_failed`, `worker_interrupted`, `not_implemented`, `validation_failed`) only when failed |
| `job_events` | Append-only audit of each transition | FK job |
| `job_results` | One structured result per job: counts and check outcomes only, never row contents (≤ 64 KiB) | PK `job_id` |
| `backups` | One row per backup attempt: times, `result`, `file_name`, `size_bytes`, `sha256`, `error_code` (`insufficient_space`, `export_failed`, `interrupted`), `kept`, `deleted` | Metadata only. A success has file, size and hash; a failure has an error code. |

Job kinds:

| Kind | Subject | Params |
|---|---|---|
| `database_check` | must be NULL | `{}` |
| `validate_clinical` | optional | `{}` |
| `import_clinical` | optional | `{}`. The queue accepts it, but the worker has no handler and fails it with `not_implemented`. |
| `refresh_wellbeing` | required | `metric` (`all`, `sleep`, `weight`, `blood_pressure`, `heart_rate`, `spo2`); optional `start` and `end` (`YYYY-MM-DD`, both or neither, 1–3661 days) |

Job functions (`SECURITY DEFINER`):

| Function | Caller | Effect |
|---|---|---|
| `request_job(id, kind, subject, params, actor, reason)` | web, CLI | Idempotent by id: an identical repeat returns the job; a different request with the same id raises `23505`. Raises `53400` when 4 jobs are queued or running. |
| `cancel_job(id, actor, reason)` | web, CLI | Cancels a queued job only. |
| `recover_interrupted_jobs(actor)` | worker | Marks jobs left `running` as failed with `worker_interrupted`. |
| `start_next_job(actor, id)` | worker | Claims the oldest queued job (or the given one); NULL if none. |
| `record_job_result(id, result, actor)` | worker | Stores the result of a running job, once. |
| `finish_job(id, state, error_code, actor)` | worker | Moves `running` to `succeeded` or `failed`. |

State machine: `queued` → `running` → `succeeded` | `failed`; `queued` → `cancelled`. One
worker at a time holds the session lock `ops_worker`. Details:
[../components/worker-and-jobs.md](../components/worker-and-jobs.md).

Registered lock names: `migrations`, `clinical_filing`, `wellbeing_import`, `ops_worker`,
`ops_queue`, `assay_review`, `sleep_refresh`, `profile_entries`, `weight_refresh`,
`profile_activity_goals`, `activity_import`, `activity_hour_import`, `heart_rate_refresh`,
`workout_heart_rate_import`, `bp_refresh`, `spo2_refresh`, `body_measurements`, `subjects`,
`access_principals`, `backup`. The migration runner uses the `migrations` id as a constant,
because the table does not exist before the baseline.

## 4. Database Logins and Grants

### 4.1 Logins

`src/db/roles.sql` creates the logins. The bootstrap superuser `postgres` runs it on the
first start of an empty volume, and bootstrap runs it again; it is idempotent. Every login is
`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS CONNECTION
LIMIT 20`. The password comes from `/run/health-postgres-secrets/postgres_<name>_password`
and must be at least 16 characters. Session settings apply in this database only.

| Login | Purpose | Session settings |
|---|---|---|
| `health_migrator` | Owns every object; migrations; bundle load and export; `backup create`; `db status` | `statement_timeout` 120 s |
| `health_agent` | Agent API (REST and MCP) | read-only, 15 s |
| `health_web_read` | Web reads, principal lookup, CLI read commands, `db check` | read-only, 15 s |
| `health_web_write` | Web writes and CLI changes, through `SECURITY DEFINER` functions | 30 s |
| `health_stats_writer` | Stats refresh and the job worker | 120 s |
| `health_device_ingest` | Device ingest service (014): authenticate phones, store batches | 30 s |

`roles.sql` also revokes all database privileges from `PUBLIC`, grants `CONNECT` to the five
logins, grants `CREATE` on the database to `health_migrator` only, and revokes all on schema
`public` from `PUBLIC`. Object grants live in the schema files. The backend also requests
read-only sessions for `agent` and `web_read` on the client side.

### 4.2 Grants

| Login | Schema usage | Privileges |
|---|---|---|
| `health_migrator` | owner | Everything |
| `health_agent` | `health`, `assay`, `wellbeing`, `profile` | SELECT on every `health` table and `exact_observations`; on `document_deletions` only `document_id`, `subject_key`, `filed_document_id`, `source_file_id`; all `assay` and `profile` tables; every derived and activity table in `wellbeing` except the three `*_imports` tables. No `intake`, `access` or `ops`. |
| `health_web_read` | all seven | SELECT on all `health`, `intake` (including `uploads`, `draft_requests`, `events`), `assay` and `profile` tables; the same `wellbeing` tables as the agent; `ops.jobs`, `job_events`, `job_results`, `lock_ids`, `backups`; `access.principals` |
| `health_web_write` | `health`, `intake`, `profile`, `access`, `ops`, `wellbeing` | EXECUTE on `health.delete_filed_document`, `create_subject`, `update_subject`, `set_default_subject`; `profile.add_entry`, `add_activity_goals`; `access.create_principal`, `update_principal`; `ops.request_job`, `cancel_job`; `wellbeing.add_body_measurement`; the web-side `intake` functions (§3.3). SELECT on `health.subjects`, `schema_migrations`, `documents`, `source_files`, `accepted_intakes`, `document_deletions`; `intake.documents`, `proposals`; all `profile` tables; `ops.jobs`, `job_events`, `job_results`; `access.principals`, `principal_events`. No direct DML. |
| `health_stats_writer` | `health`, `profile`, `wellbeing`, `ops`, `intake` | SELECT on all `health`, `profile` and `wellbeing` tables; INSERT, UPDATE, DELETE on the derived `wellbeing` tables (§3.6); SELECT on `ops.lock_ids`, `ops.jobs`; on `intake.documents` only `id`, `subject_key`, `sha256`; EXECUTE on `ops.lock_id`, `recover_interrupted_jobs`, `start_next_job`, `record_job_result`, `finish_job`, `wellbeing.valid_flags`, `intake.claim_extraction`, `record_extraction`, `fail_extraction` |
| `health_device_ingest` (014) | `device_sync` | EXECUTE on `device_sync.authenticate`, `store_batch` only; no table privileges |
| `health_stats_writer` additions (015) | `device_sync` | SELECT on `device_sync.batches` (id, connection, subject, batch id, receive time, body) and `batch_imports`; EXECUTE on `device_sync.import_batch`, `fail_batch`, `retry_failed` (016); SELECT, DELETE on `device_sync.rebuild_days` (016); INSERT, UPDATE, DELETE on `wellbeing.activity_sources`, `activity_days`, `activity_day_evidence`, `activity_hours`, `activity_hour_evidence` (Apple Health activity series) |
| `health_intake_agent` | `intake`, `health` | SELECT on `intake.documents`, `proposals`, `draft_requests`, `draft_answers` (013), `transcriptions`; on `health.accepted_intakes` and `document_deletions` only `document_id`; EXECUTE on `intake.claim_draft`, `fail_draft`, `agent_transcribe`, `agent_propose`, `is_discarded`, `latest_transcription`, and (010) `chat_upload`, `create_review_card`, `record_review_intent`, `agent_request_revision`. No `health` content, `access`, `ops` or `wellbeing`; cannot decide or file. |

No default privileges exist for other logins. A table added by a migration stays invisible
to them until the migration grants it.

### 4.3 Writers

| Data | Written by |
|---|---|
| Evidence (`health`, `intake`, `assay`), activity tables | `bundle load` as `health_migrator` |
| Intake uploads, draft requests, proposals, decisions, filed intake documents and rows | the `intake.*` functions (§3.3) via `health_web_write` and `health_stats_writer` |
| Manual body measurements | `wellbeing.add_body_measurement()` via `health_web_write` |
| Deletion receipts, subjects, profile, principals, job requests | `SECURITY DEFINER` functions via `health_web_write` |
| Device sync settings, connections and their events | `device_sync.*` functions via `health_web_write` (Admin › Device sync) |
| Device sync batches | `device_sync.store_batch` via `health_device_ingest` |
| Apple Health observations and records, batch imports | `device_sync.import_batch` / `fail_batch` via `health_stats_writer` (worker, `device-sync import`) |
| Apple Health activity series | the import as `health_stats_writer` (`device_sync/activity.py`) |
| Derived wellbeing tables | stats refresh as `health_stats_writer` |
| Job state and results | worker functions as `health_stats_writer` |
| `ops.backups` | `backup create` as `health_migrator` |

## 5. Invariants

### 5.1 Evidence domains

- `evidence_domain` (`clinical` | `wellbeing`) is on `source_files`, `observations` and
  `quality_issues`.
- `ingest_source` is `reviewed_medical`, `huawei_health_export` or `manual_entry`. It is on
  `source_files`, `observations`, `quality_issues`, `weight_days`, `bp_measurements`,
  `resting_heart_rate_days` and `spo2_days`.
- Clinical reads filter `evidence_domain='clinical'`. `exact_observations` is clinical-only.
  Wellbeing values are never pooled with clinical values.
- Every `wellbeing` evidence trigger requires the wellbeing domain on the cited
  observation, or on the cited record's file for activity.
- `observation_sources` does not check that an observation and its record share a domain.
  `db check` (job `validate_clinical`) reports such rows.

### 5.2 Values, qualifiers and units

- A censored result is a `qualifier` (`<`, `<=`, `>`, `>=`) plus a numeric bound in
  `value_num`. Only `=` rows reach `exact_observations`. Free-text results use `value_text`.
- `unit` is the normalized unit. `raw_unit` is the source unit, kept verbatim.
  `unit_status` is `confirmed` or `unverified`. Aggregates never pool different units.
- `origin` keeps `clinical`, `device`, `manual`, `estimated`, `patient_reported` and
  `unknown` apart. Only measured origins (`clinical`, `device`, `manual`) reach
  `exact_observations`.
- `reference_text` keeps the reference range as printed. `quality_status` (`valid`,
  `flagged`, `unverified`, `ambiguous`), `flags`, `is_preferred` and `quality_issues` keep
  quality information. Stats refreshes read only preferred, valid rows.
- Canonical units of wellbeing metrics (`CANONICAL_UNITS` in
  `src/backend/health_assist/wellbeing/common.py`):

| Metric | Unit |
|---|---|
| `body_weight`, `body_composition.muscle_mass` | kg |
| `body_composition.fat_percentage`, `body_composition.total_body_water_percentage`, `oxygen_saturation` | % |
| `body_composition.waist_circumference` | cm |
| blood pressure | mmHg |
| heart rate (dynamic, resting, pulse) | bpm |
| move, exercise, steps | kcal, min, count |

- Derived rows store the canonical unit. `unit_basis` is `source` when the source confirmed
  the unit and `default` when it was assumed. Blood pressure uses `systolic_basis`,
  `diastolic_basis` and `pulse_basis`; activity keeps the basis on `activity_sources`.
  Body weight is always kg.

### 5.3 Provenance

- Every observation links to one or more `source_records` through `observation_sources`.
  The schema does not force the link; `db check` reports observations without it.
- Records carry `record_hash` and the raw `payload`. Files carry `sha256`, `bytes` and
  `path`.
- `semantic_key` is unique per subject, so importing the same value twice never creates a
  duplicate.
- Intake chains are hash-bound: proposal hash → decision → accepted intake → filed source
  file. Assay applications bind the result hash. Deletion receipts bind the source hash.
- Derived and activity rows link back to observations or records. Triggers validate each
  link (§3.6, §3.7).
- A manual body measurement creates one source file `manual/<uuid>` (kind `manual entry`,
  hash and size of the canonical entry JSON, no file on disk), one record naming the actor
  and entry time, and one observation (`origin='manual'`, confirmed unit, day precision).
  Entries are never edited. A newer entry for the same day and metric wins in reads.

### 5.4 Time and date precision

| Column | Meaning |
|---|---|
| `collection_date DATE` | Local calendar day. The only time field of a date-only clinical result. |
| `collection_local TIMESTAMP` | Local wall-clock time, no zone |
| `timezone_name TEXT` | The device's fixed UTC offset string (for example `+0100`), not an IANA zone. NULL when unknown. |
| `start_at`, `end_at TIMESTAMPTZ` | Instants |
| `start_epoch_ms`, `end_epoch_ms` | Raw device epoch values |
| `time_precision` | `day`, `minute`, `second`, `millisecond` or `unknown` |

- Every observation has `collection_date` or `start_at`.
- An unknown offset or date precision is stored as unknown, never guessed.
- `db check` reports day-precision values that carry an instant, and reviewed clinical
  observations with invented instants or time zones.

### 5.5 Wellbeing rows

- `day` is the local calendar day under the row's offset. Offsets are
  `utc_offset_minutes INTEGER` between -840 and 840.
- When the device offset is missing or invalid, the subject's `home_timezone` is used and
  `offset_assumed` (a column, or the flag on `sleep_days`) is set.
- `source_key` is the SHA-256 of the metric and the series identity: `ingest_source`,
  `device_code`, `source_code`, and for heart rate also `raw_unit`. The method version is
  not part of the key, so keys survive method changes.
- `method_version` is in every derived primary key. A refresh deletes every row of its
  subject and day range, whatever the method, and rewrites it.
- `flags TEXT[]` is checked by `wellbeing.valid_flags()`: `partial`, `overlap_resolved`,
  `tie_averaged`, `tie_resolved`, `offset_assumed`, `split_at_midnight`, `unit_defaulted`,
  `low_coverage`, `inputs_discarded`, and the activity import flags
  `conflicting_snapshots`, `missing_or_invalid_source_value`, `source_merged_fields`,
  `source_merged_steps`, `source_merged_calorie`. Flags are hints; they never hide data.
  A new flag needs a new migration.

## 6. Subjects

- `health.subjects` holds every person. Exactly one row has `is_default=true`: a partial
  unique index allows at most one, and a deferred constraint trigger requires one at commit.
- The baseline seeds one subject: `default`, display name `Default`, time zone `UTC`. It is
  the only literal subject key in the schema.
- `subject_key NOT NULL` with an FK is on every subject-owned top-level table:
  `import_runs`, `source_files`, `observations`, `quality_issues`, `intake.documents`, and
  all `profile` and `wellbeing` tables.
- Child tables (`source_records`, both sides of `observation_sources`, `documents`, filed
  intake tables, `intake` children, `wellbeing` evidence links) carry `subject_key` with
  composite FKs, so cross-subject links are impossible.
- Global rows: `assay` mappings, `ops.lock_ids`, `ops.backups`. `ops.jobs.subject_key` is
  NULL for system jobs. `access.principals.subject_key` is NULL for admins.
- No function or view names a subject. Callers pass it. The backend scopes every query to
  the request's subject; the database does not filter rows by subject per login.

## 7. Carried in Bundles vs. Rebuilt

The list is in `src/backend/health_assist/bundle/tables.py`. Format and load are in
[bundle.md](bundle.md).

| Carried | Rebuilt after load | Not carried |
|---|---|---|
| `health.subjects` (upserted; a bundle without it maps its one subject to the default subject or `--target-subject`); `health` evidence, documents, filed intake tables and deletion receipts; all `intake` and `assay` tables; `profile.entries`, `activity_goal_entries`; all `wellbeing.activity_*`, `workout_heart_rate` and the three `*_imports` tables; `ops.jobs`, `job_events`; `access.principals`, `principal_events`; all `device_sync` tables (014, 015, 016; token hashes included, so paired phones keep working after a restore, and `batch_imports`, so restored batches are not imported twice) | Every derived `wellbeing` table (§3.6), by `stats refresh` per subject | `health.schema_migrations`, `ops.lock_ids` (created by the schema), `ops.job_results`, `ops.backups` |

- Every carried table except `health.subjects` must be empty in the target before a load.
- Bundles use the `001_baseline` column layout. A migration that changes a carried table's
  columns needs a new bundle schema. Migrations 002, 004, 005 and 006 keep the layout.
- `003_profile_without_muscle_mass` removed `profile.muscle_mass_entries`. Export omits it;
  a load requires that bundle member to be empty.
- A bundle that holds manual body measurements (`manual_entry`) loads only into a database
  at `004_wellbeing` or later.

## 8. Integrity and Size Rules

| Rule | Where |
|---|---|
| FK columns are the leading part of an index | all tables |
| Enumerations are CHECKs. Free labels (`source_files.kind`, `source_status`, `documents.kind`) have a length and character-class CHECK. | all tables |
| Text columns have length bounds | all tables |
| JSONB has a type check and a size bound | `source_records.payload` 1 MiB; `observations.flags`, `quality_issues.detail`, `*_imports.counts` 16 KiB; `import_runs.summary`, `evidence` columns, `activity_workouts.raw_values`, `ops.job_results.result` 64 KiB; `intake.proposals.payload`, `accepted_intakes.payload` 256 KiB; `intake.documents.pages` 2 MiB; `workout_heart_rate.samples`, `source_lines` 1 MiB; `assay.mapping_versions.payload` 20000 bytes; `ops.jobs.params` 4 KiB (requests ≤ 1 KiB) |
| Binary and text payloads are bounded | `intake.documents.original` 10 MiB; `health.documents.content` 10 MiB |
| Numbers reject NaN and infinity and have plausible bounds | observations, profile, pharmacy, wellbeing |
| Intervals: end not before start | records, observations, sessions, intervals, workouts |
| Advisory lock ids come from `ops.lock_ids` | all functions and refresh code |
| No write function deletes rows | deletion receipts are tombstones; principals are disabled; profile and audit tables are append-only |

## 9. Access

- `access.principals`: `id`, `auth_method` (`google`), `identity` (lower-case trimmed email,
  3–254 characters), `role` (`admin` | `user` | `reader`), `subject_key`, `enabled`,
  `created_at/by`, `updated_at/by`.
- UQ (`auth_method`, `identity`). `subject_key` is NULL exactly when the role is `admin`
  (all subjects). `user` and `reader` are bound to one subject.
- Rows are never deleted; a principal is disabled instead.
- `access.create_principal(method, identity, role, subject, actor)` and
  `access.update_principal(id, role, subject, enabled, actor)` are the only writers. They
  take lock `access_principals` and append a `principal_events` row.
- The web backend reads `principals` as `health_web_read`. An identity without an enabled
  entry has no access.
- The local administrator is not stored. Local identities are always `admin`.

Role behaviour in the web app is in [web-app.md](web-app.md).

## 10. Migration Files

The runner applies these in order. Never edit an applied file; add a new numbered file.

| File | Adds |
|---|---|
| `001_baseline.sql` | All schemas, tables, views, functions, triggers and grants; the lock registry; the `default` subject |
| `002_admin_jobs.sql` | Job error codes `not_implemented` and `validation_failed`; `ops.job_results` and `record_job_result()`; web read of job results and the lock registry; worker read of upload hashes |
| `003_profile_without_muscle_mass.sql` | Drops `profile.muscle_mass_entries` and `add_muscle_mass()`. Refuses to run when the table holds rows. |
| `004_wellbeing.sql` | `ingest_source='manual_entry'`; flag `tie_resolved`; job metric `spo2`; `resting_heart_rate_days`, `spo2_days`, `spo2_samples`; read indexes on (`subject_key`, `source_key`, `day`); `wellbeing.add_body_measurement()` |
| `005_backups.sql` | `ops.backups` and lock `backup` |
| `006_sleep_coverage.sql` | Night timing and stage coverage on `sleep_days`; flags `low_coverage` and `inputs_discarded` |
| `007_intake_write.sql` | `intake.uploads`, `draft_requests`, `events`; the intake write functions (§3.3); job kind `intake_extract` |
| `012_profile_sex_waist.sql` | `profile.attributes` (biological sex) and `profile.set_attribute()`; `wellbeing.add_body_measurement()` accepts `body_composition.waist_circumference` (cm) |
| `011_assay_write.sql` | `assay.metric_links`; `assay.create_mapping`, `apply_mapping`, `revoke_mapping`, `link_metric`, `unlink_metric` (`health_web_write`, lock `assay_review`) |
| `010_intake_chat.sql` | `access.chat_links`, `link_chat`, `unlink_chat`; Telegram intake functions `intake.chat_upload`, `create_review_card`, `record_review_intent`, `agent_request_revision`; a consented chat upload gets its draft request when its text is read (`record_extraction` replaced); events `draft_consented`, `review_choice` |
| `009_intake_transcriptions.sql` | `intake.transcriptions`; transcription and agent functions; grants of `health_intake_agent`; `add_proposal` and `decide` learn transcription versions |
| `013_intake_answers.sql` | `intake.draft_answers`; `intake.request_revision()` (a revision request with answers to the base revision's open questions; `health_web_write`); SELECT on the answers for `health_intake_agent` |
| `014_device_sync.sql` | Schema `device_sync` (§3.9): settings, connections, events, batches and their functions; grants of `health_device_ingest` (login added in `roles.sql`); web logins read connections without `token_sha256` and batches without `body_gzip` |
| `015_device_sync_import.sql` | `ingest_source` `apple_health_sync`; flag `sessions_from_stages`; lock `device_sync_import`; index `source_records_native`; `device_sync.batch_imports`, `import_batch()`, `fail_batch()`; grants of the worker for the import and the Apple Health activity series |
| `016_device_sync_rebuild.sql` | `device_sync.rebuild_days` and `mark_rebuild_days()`; `import_batch()` marks the days to rebuild; `retry_failed()`; job metric `activity`; marks every day with synced observations once and removes the evidence links of the Apple Health activity series |
| `017_bp_time_pairing.sql` | Flag `paired_by_time`; `wellbeing.validate_bp_measurement()` also accepts two synced samples with the same source, device and time; marks the days of synced blood pressure for a rebuild |
| `018_sync_identity_per_type.sql` | `import_batch()` applies replacements per sample type; observations wrongly hidden before are preferred again and their days marked for a rebuild |
| `019_synced_workouts.sql` | Synced workouts: rebuild target for `activity.workout`, any workout type, view `wellbeing.workout_days`, worker DML on `activity_workouts`; workouts synced before become observations |
| `020_sample_reads.sql` | `wellbeing.samples()`; drops the derived tables `heart_rate_samples` and `spo2_samples` |
| `008_intake_discard.sql` | Discard and reopen uploads: event kinds `discarded`, `reopened`; upload failure code `discarded`; `intake.is_discarded`, `discard_upload`, `reopen_upload` |

## 11. Limits and Known Gaps

- Row-level security is not implemented. The backend does the subject scoping; read logins
  can read every subject's rows.
- Assay mappings are written by bundle load and by the web app (`011`); applications bind to
  the fingerprint computed by the application.
- Clinical documents arrive by bundle load or through intake (upload, review, accept).
  No importer writes clinical observations or device evidence directly. Job kind
  `import_clinical` fails with `not_implemented`.
- Constraints do not enforce provenance links or domain agreement in `observation_sources`;
  `db check` does.
- `health.source_records` and `observations` keep offsets as text (`timezone_name`). Only
  `wellbeing` tables use `utc_offset_minutes`.
