# Data Model

This file specifies the PostgreSQL data model: schemas, tables, views, functions,
triggers, database roles and grants, and the invariants they enforce. It describes the
state after legacy migrations 001–034, lists schema defects found in that SQL, defines
the **Target** baseline that replaces those migrations, and lists candidate causes of
slow graph reads. Ingestion and derivation rules are in [clinical.md](clinical.md) and
[wellbeing.md](wellbeing.md). Web authorization is in [web-app.md](web-app.md).

Conventions: `legacy: path:line` cites the legacy code. "Writer" and "Reader" give the
module and the database login it uses. All rows use `subject_key='local'`. The subject
key is hard-coded in application SQL and in every `SECURITY DEFINER` function.

## 1. Schemas

| Schema | Purpose | Created by |
|---|---|---|
| `health` | Core evidence: source files and records, observations with provenance, documents, filed intake results, deletion receipts, import runs, `schema_migrations` | Migration runner code, not a migration (legacy: app/database.py:42-43) |
| `intake` | Uploaded originals, extraction proposals, review decisions, chat review cards | 002 |
| `assay` | Reviewed mappings from intake lab results to canonical metrics | 017 |
| `ops` | Operator job queue and job audit events | 015 |
| `wellbeing_stats` | Derived daily wellbeing summaries (sleep, weight, BP, heart rate) and imported activity data | 021 |
| `wellbeing_profile` | Append-only, revisioned subject profile: birth date, height, muscle mass, activity goals | 022 |
| `public` | Unused. All privileges are revoked from PUBLIC (legacy: database/init/01-roles.sql) | — |

`health_migrator` owns every schema and object. Each `SECURITY DEFINER` function
therefore runs with owner rights.

## 2. Tables

### 2.1 `health`

| Table | Purpose / key columns | Keys and constraints | Writer | Reader |
|---|---|---|---|---|
| `schema_migrations` | `version`, `sha256`, `applied_at`. The runner refuses a changed checksum. | PK `version` | runner, migrator (legacy: app/database.py:36-53) | API health check (reader), operations dashboard (reviewer_ui) |
| `subjects` | `subject_key`, `description`. One seeded row, `local`. | PK | migration only | FK target |
| `source_files` | One imported file: `path`, `sha256`, `bytes`, `kind`, `evidence_domain`, `ingest_source`, `source_status`, `duplicate_of`, `source_error`, `record_count` | PK id; UNIQUE `path`; sha256 hex CHECK; domain/ingest enums | populate and huawei (importer); intake filing (intake, reviewer, reviewer_ui); activity import (migrator) | all read paths for citations |
| `source_records` | One raw record in a file: `record_key`, `record_hash`, `type_code`, `device_code`, `source_code`, `source_version`, time fields (§4.4), `payload` JSONB, Huawei `record_index`, `native_id`, `record_version`, `start/end_epoch_ms` | PK id; UNIQUE (`source_file_id`,`record_key`); partial UNIQUE (`source_file_id`,`record_index`); interval CHECKs | populate, huawei (importer); activity import (migrator) | provenance joins; reviewer_ui (009) |
| `observations` | Normalized value: `semantic_key` (dedup hash), `metric`, `value_num`/`value_text`, `qualifier`, `unit`, `raw_unit`, `unit_status`, `origin`, `quality_status`, `reference_text`, time fields, `is_preferred`, `device_code`, `source_code`, `flags` JSONB, `evidence_domain`, `ingest_source`, `series_key`, `version` | PK id; UNIQUE `semantic_key`; metric regex; value present; no NaN/Inf; date or instant required; enums for qualifier, unit_status, origin, quality_status, time_precision, domain | populate, huawei (importer) | medical tools (reader); stats refresh (migrator); wellbeing reads (reviewer_ui) |
| `observation_sources` | Observation-to-record provenance (many-to-many) | PK (`observation_id`,`record_id`) | populate, huawei (importer) | all citation queries |
| `quality_issues` | Import diagnostics: `issue_key` hash, `code`, `detail` JSONB, optional file/record, domain, ingest source | PK `issue_key` | populate, huawei (importer) | validation CLI |
| `import_runs` | `status` running/completed/failed, `summary` JSONB | PK id | populate, huawei (importer) | operations dashboard (reviewer_ui) |
| `documents` | Filed document text: `source_file_id`, `kind`, `content`, `trust_note` | PK id; UNIQUE `source_file_id` | populate (importer); intake filing (intake, reviewer, reviewer_ui) | document search/read (reader) |
| `accepted_intakes` | Accepted proposal snapshot: `document_id`, `revision`, `proposal_sha256`, `decision_id`, `payload` | PK `document_id`; UNIQUE `source_file_id`, `decision_id`; FK to proposal revision | intake/store.py (reviewer, reviewer_ui) | intake, assays, deletion |
| `medication_orders` | Prescribed drug lines with `indication_source` and `evidence` JSONB | FK `accepted_intakes`; date-order CHECK | intake/store.py (reviewer, reviewer_ui) | reader (default grant) |
| `pharmacy_sales` / `pharmacy_items` | Receipt header (`currency`, `currency_source`, `total_price`) and lines | ISO currency regex; bounded numeric CHECKs | intake/store.py (reviewer, reviewer_ui) | reader |
| `intake_laboratory_results` | Lab lines as written: `test_name`, `result_text`, `unit`, `reference_text`, `specimen`, `method`, `laboratory`, `accession`, `evidence` | FK `accepted_intakes`; length ≤200 on later columns | intake/store.py (reviewer, reviewer_ui) | assays (intake, reviewer, reader) |
| `document_deletions` | Deletion receipt (tombstone): `document_id`, `filed_document_id`, `source_file_id`, `source_sha256`, `deleted_by`, `reason` | PK `document_id`; UNIQUE filed doc and file | `health.delete_filed_document()` only | reads exclude tombstoned documents; reader sees two columns only |

View `health.exact_observations` returns observations with `evidence_domain='clinical'`,
`qualifier='='`, numeric value, `is_preferred`, `quality_status='valid'` and
`unit_status='confirmed'`. It is the only source for pooled clinical summaries
(legacy: app/medical_tools.py:81). It is defined as `SELECT *`.

Function `health.delete_filed_document(...)`, `SECURITY DEFINER`, advisory lock: inserts
a receipt only for a clinical, `reviewed_medical`, `intake/%` file that has no source
records, and only after an optimistic snapshot check (source hash, filename, latest
revision, proposal hash, accepted flag). Rows are never physically deleted. Granted to
reviewer and reviewer_ui.

### 2.2 `intake`

| Table | Purpose / key columns | Keys and constraints | Writer | Reader |
|---|---|---|---|---|
| `documents` | Uploaded original: `sha256`, `filename`, `media_type` (pdf/jpeg/png/markdown), `original` BYTEA (1 B–10 MiB), `pages` JSONB (1–30), `extraction_method` | PK uuid; UNIQUE sha256 | intake-api (intake) | reviewer, reviewer_ui |
| `proposals` | Extraction proposal per revision, `payload` JSONB | PK (`document_id`,`revision`); UNIQUE (`document_id`,`sha256`) | intake (intake) | reviewer, reviewer_ui |
| `decisions` | accept/reject/defer/correct with `reviewer`, `reason`, `clarifications_acknowledged` | PK id; FK proposal revision | intake CLI (reviewer), web (reviewer_ui) | all intake roles |
| `review_cards` | Chat review card bound to proposal and source hashes and a chat user id; expires after 30 min by default | PK uuid; FK proposal revision | intake (intake) | reviewer, reviewer_ui |
| `review_intents` | Accept/reject tap on a card | UNIQUE `card_id` | intake (intake) | reviewer, reviewer_ui |

### 2.3 `assay`

| Table | Purpose | Keys | Writer | Reader |
|---|---|---|---|---|
| `mapping_versions` | Proposed mapping payload (≤20000 bytes) citing an evidence lab result | PK (`mapping_id`,`version`); UNIQUE with sha | assays.py (intake) | reviewer |
| `mapping_decisions` | approve/reject per version | PK (`mapping_id`,`version`) | assays.py (reviewer) | reviewer |
| `mapping_revocations` | Revoke an approved version | PK same | reviewer | reviewer |
| `result_applications` | Apply an approved mapping to a lab result, with `result_sha256` | PK uuid; UNIQUE (`result_id`,`mapping_id`,`version`) | reviewer | reviewer |
| `application_revocations` | Revoke one application | PK `application_id` | reviewer | reviewer |

View `assay.active_applications`: approved, not revoked, and neither the result nor the
mapping evidence belongs to a deleted document. Reader has full SELECT. reviewer_ui can
read two columns only.

### 2.4 `ops`

| Object | Purpose | Notes |
|---|---|---|
| `jobs` | Queue: `kind` (`database_check`, `validate_medical`, `import_medical`), `state`, `requested_by`, `reason` (5–500 chars), times, `error_code` | Indexes for recent and queued jobs |
| `job_events` | Append-only audit per job transition | FK `jobs`; index (`job_id`,`id`) |
| `request_job()` | Idempotent by job id; advisory lock; rejects when 4 jobs are already queued or running | `SECURITY DEFINER`; reviewer_ui |
| `cancel_job()` | Cancels queued jobs only | `SECURITY DEFINER`; reviewer_ui |

The worker `run_next` runs as migrator (legacy: app/operations.py:112-140). No caller
exists in the legacy repository (unverified how it is triggered).

### 2.5 `wellbeing_stats`

All tables use day columns that are **local calendar days** of the recorded offset.
`source_key` is a SHA-256 over the device/source/unit tuple that defines one series.

| Table | Purpose / key columns | PK | Integrity | Writer (migrator) | Reader (reviewer_ui) |
|---|---|---|---|---|---|
| `sleep_days` | Per-night totals: `sleep_ms`, `session_ms`, `covered_ms`, `awake_ms`, `nap_ms`, `unknown_ms`, counts, `partial`, `awakening_count`, `boundary_variant_count` | (subject, `sleep_day`, source, `method_version`) | ms CHECKs | sleep_stats.py | sleep_stats_read.py |
| `sleep_sessions` | Recorded sessions with `recorded_offset` | parent PK + `ordinal` | FK cascade | sleep_stats.py | same |
| `sleep_intervals` | Stage intervals (deep/light/dream/awake/nap/unknown) with `session_ordinal` | parent PK + `ordinal` | FK cascade; trigger: inside its session, same offset | sleep_stats.py | same |
| `sleep_interval_observations`, `sleep_session_observations` | Evidence links to `sleep.stage` / `sleep.session` observations | link PKs | triggers check domain, ingest source, metric, and session bounds/offset/device; one exception is tied to method `huawei-stage-session-v3` (030) | sleep_stats.py | evidence endpoint |
| `weight_days` | Latest weight per day per series: `value_num`, `observation_id`, `sample_count`, `ambiguous`, `unit`, `raw_unit`, `unit_status`, `unit_basis`, `source_type`, `ingest_source` | (subject, `weight_day`, source, method) | ambiguous ⇔ no value; trigger: `body_weight` wellbeing observation; unit-rule CHECK (027) | weight_stats.py | weight_stats_read.py |
| `weight_samples` | All samples of the day | parent PK + `observation_id` | FK cascade; same trigger; value > 0 | weight_stats.py | same |
| `bp_measurements` | Paired systolic/diastolic from the same source record, optional pulse, per-component raw unit, basis and origin | (subject, `bp_day`, source, method, `pair_key`) | diastolic < systolic; trigger checks the pair shares one wellbeing record and the values match | bp_stats.py | bp_stats_read.py |
| `heart_rate_days` | min, max, sum, count, excluded count, units | (subject, `heart_day`, source, method) | value CHECKs | heart_rate_stats.py | heart_rate_stats_read.py |
| `heart_rate_samples` | Sample links by `measured_at` | parent PK + `measured_at` | FK cascade; trigger matches the observation to day, device, unit, preferred and valid | heart_rate_stats.py | same |
| `activity_sources` | Activity series: `device_code`, `source_code`, `mapping_version`, `unit_basis` (`source-confirmed`/`operator-approved`) | (subject, source) | — | ingestion/activity.py | activity_stats_read.py |
| `activity_days` | Daily move/exercise/steps `value` or `unavailable_reason`, `partial`, `quality_flags` | (subject, source, `activity_day`, `metric`) | steps integral; value bounds | ingestion/activity.py | same |
| `activity_day_evidence` | Day-to-record links | day PK + `record_id` | trigger: wellbeing record of the subject | same | `ELIGIBLE_DAYS` filter |
| `activity_hours` | Hourly values with `utc_offset_minutes`, `method_version`, `quality_flags` | day PK + `start_at` | ≤1 h; local hour aligned; local date = `activity_day` | ingestion/activity_hours.py | hourly graph |
| `activity_hour_evidence` | Hour-to-record links | hour PK + `record_id` | trigger | same | — |
| `activity_workouts` | Workout: `activity` enum, duration, kcal, steps, distance, average pulse, `raw_values` JSONB | (subject, source, `workout_key`) | local date = `activity_day` | ingestion/activity.py | workouts/breakdown |
| `activity_workout_evidence` | Workout-to-record links | workout PK + `record_id` | trigger | same | — |
| `workout_heart_rate` | Per-workout HR curve as JSONB arrays `samples`, `source_lines` | workout PK | trigger: record is in workout evidence | workout_heart_rate.py | workout HR endpoint |
| `activity_imports`, `activity_hour_imports`, `workout_heart_rate_imports` | One row per imported bundle (`bundle_sha256`, `counts`). A different bundle is refused ("reconciliation required"). | `bundle_sha256` | — | importers | not granted to reviewer_ui |

Sleep, weight, BP and heart-rate tables are **derived** from `health.observations` and
can be rebuilt by refresh. Activity tables are **primary** data imported from bundles,
with evidence rows written to `health.source_files`/`source_records` under paths
`huawei/activity-v1/...` (legacy: app/ingestion/activity.py:103-118). They cannot be
rebuilt from observations and must be carried in the data bundle.

### 2.6 `wellbeing_profile`

| Table | Columns | Write function (`SECURITY DEFINER`, reviewer_ui) |
|---|---|---|
| `entries` | `revision` identity, `kind` (`birth_date`/`height`), `birth_date`, `height_cm` (0–500, NULL = cleared), `effective_date` (height only), `recorded_by` | `add_entry(kind, birth, height, effective, expected, actor)` |
| `muscle_mass_entries` | `measured_day`, `mass_kg` (NULL = cleared) | `add_muscle_mass(...)` |
| `activity_goal_entries` | `move_kcal`, `steps` | `add_activity_goals(...)` |

Every function validates its input, takes a per-table advisory lock, and applies
optimistic concurrency: `expected` must equal the current maximum revision, otherwise
it returns `conflict`. The result is `invalid` / `conflict` / `saved` plus a revision.
The current value is the latest revision (height: latest `effective_date ≤ day`, then
the latest revision). Writes go through legacy: app/wellbeing_profile.py.

## 3. Database Roles

### 3.1 Logins and users

Roles are created by legacy: database/init/01-roles.sql with passwords from secret files.
The bootstrap superuser `postgres` is used only for init, backup and restore
(legacy: scripts/backup.py:23, scripts/restore.py:36).

| Role | Session settings | Used by |
|---|---|---|
| `health_migrator` | 120 s timeout | migration runner; all stats refreshes (sleep, weight, BP, heart rate); activity, activity-hour and workout-HR imports; ops worker (tools container) |
| `health_importer` | 120 s | clinical populate (legacy: app/ingestion/populate.py:37); Huawei bundle import (legacy: app/ingestion/huawei.py:303) |
| `health_reader` | read-only transactions, 15 s | medical API REST and MCP (`medical_tools.py`), CLI queries, `database_check` job, assay reads |
| `health_intake` | 120 s | intake-api and intake CLI: uploads, proposals, review cards, mapping proposals |
| `health_reviewer` | 120 s | intake operator CLI: decisions, filing, assay review, deletion |
| `health_reviewer_ui` | 120 s; reads set a 5 s local timeout | web backend (`reviewer_api.py`): all dashboards, profile writes, ops requests, intake review, deletion |

### 3.2 Effective grants after 034

| Role | Schema USAGE | Privileges |
|---|---|---|
| migrator | owner of all | Everything; `CREATE` on the database |
| importer | health | SELECT/INSERT/UPDATE on the 001 tables (`source_files`, `source_records`, `observations`, `observation_sources`, `documents`, `quality_issues`, `import_runs`); SELECT only on `subjects`, `schema_migrations`; 001 sequences; SELECT `exact_observations`. No rights on any later `health` table. |
| reader | health, assay | SELECT on every `health` table and view through `ALTER DEFAULT PRIVILEGES` (including intake-filed clinical tables); `document_deletions` limited to (`document_id`,`source_file_id`) (019); SELECT `assay.active_applications`. No access to wellbeing_stats, wellbeing_profile, intake or ops. |
| intake | intake, health, assay | intake: SELECT/INSERT `documents`, `proposals`, `review_cards`, `review_intents`; SELECT `decisions`. health: SELECT/INSERT `source_files`, `documents`; SELECT `accepted_intakes`, `intake_laboratory_results`, `document_deletions`. assay: SELECT/INSERT `mapping_versions`. |
| reviewer | intake, health, assay | SELECT all intake tables; INSERT `decisions`. health: SELECT/INSERT on filed tables, `source_files`, `documents`; UPDATE `documents`, `source_files`; SELECT `document_deletions`; EXECUTE `delete_filed_document`. assay: SELECT all; INSERT decisions, revocations, applications. |
| reviewer_ui | intake, health, ops, assay, wellbeing_stats, wellbeing_profile | intake: SELECT 5 tables, INSERT `decisions`. health: SELECT/INSERT/UPDATE on filed tables, `source_files`, `documents`; SELECT `source_records`, `observations`, `observation_sources`, `import_runs`, `schema_migrations`, `document_deletions`; EXECUTE `delete_filed_document`. ops: SELECT, EXECUTE `request_job`/`cancel_job`. assay: two columns of `active_applications`. wellbeing_stats: SELECT on all except the three `*_imports` tables. wellbeing_profile: SELECT plus EXECUTE the three `add_*` functions. |

`ALTER DEFAULT PRIVILEGES` exists only for `health_reader` in schema `health`. Every
other grant is per object, so new tables are invisible to other roles until granted.

## 4. Invariants

### 4.1 Evidence domains
- `evidence_domain` (`clinical`|`wellbeing`) is on `source_files`, `observations` and
  `quality_issues`. `ingest_source` is `reviewed_medical`|`huawei_health_export`.
- Clinical reads filter `evidence_domain='clinical'`. Wellbeing reads and every
  `wellbeing_stats` trigger require `wellbeing` on both the observation and, where
  checked, the source file (legacy: app/medical_tools.py:29,52).
- `exact_observations` is clinical-only. Wellbeing values are never pooled with clinical values.
- The schema does not stop a clinical observation from linking to a wellbeing source
  record (no cross-check in `observation_sources`).

### 4.2 Values, qualifiers, units
- A censored result is stored as `qualifier` (`<`, `<=`, `>`, `>=`) plus a numeric bound
  in `value_num`. Only `=` rows reach `exact_observations`. Free-text results use `value_text`.
- `unit` is the normalized unit. `raw_unit` is the device unit, kept verbatim.
  `unit_status` is `confirmed` or `unverified`. Aggregates group by unit and never pool
  different units (legacy: app/medical_tools.py:81). Stats tables include the unit tuple
  in `source_key`, so each unit is a separate series.
- `origin` keeps `clinical`, `estimated`, `manual`, `device`, `patient_reported` and
  `unknown` apart. `reference_text` keeps the reference range as printed.
- `quality_status` (`valid`/`flagged`/`unverified`/`ambiguous`), `flags` JSONB,
  `is_preferred` and `quality_issues` keep quality flags. Stats refreshes read only
  preferred, valid, `=` rows.
- Unit-rule bases: weight `unit_basis` is `source` or `operator-range-kg-v1`. The CHECK
  in 027 forces kg/confirmed and a fixed operator-chosen range. BP
  `systolic_basis`/`diastolic_basis` is `operator-mmhg-v1` for every unverified value,
  with no range (legacy: app/bp_stats.py:44).

### 4.3 Provenance
- Every observation links to ≥1 `source_records` row through `observation_sources`
  (enforced by importers, not by the schema). Records carry `record_hash`. Files carry
  `sha256`, `bytes` and path.
- `semantic_key` makes imports idempotent. Importers re-read existing rows and fail on
  any difference (legacy: app/ingestion/huawei.py:320-330).
- Intake chains are hash-bound: proposal sha → decision → accepted intake → filed source
  file. Assay applications bind the result sha. Deletion receipts bind the source sha.
- Stats rows link back to observations or records, and triggers validate each link.

### 4.4 Time
| Column | Meaning |
|---|---|
| `collection_date DATE` | Local calendar day. The only time field for date-only clinical results. |
| `collection_local TIMESTAMP` | Local wall-clock time, no zone |
| `timezone_name TEXT` | Huawei: fixed UTC offset string from the device (`±HHMM`), not an IANA zone. NULL when unknown. |
| `start_at`/`end_at TIMESTAMPTZ` | UTC instants |
| `start/end_epoch_ms` | Raw device epoch values |
| `time_precision` | `day`/`minute`/`second`/`millisecond`/`unknown` |

If the offset is unknown, `collection_date` and `collection_local` stay NULL and are not
guessed (legacy: app/ingestion/huawei.py:155-164). Every row needs a date or an instant.
Stats day columns are local days. Offsets are stored as `recorded_offset TEXT` (sleep),
`timezone_name` (BP) or `utc_offset_minutes INTEGER` (activity, CHECK-validated).

## 5. Known Schema Issues (verified in SQL)

| # | Issue | Where |
|---|---|---|
| 1 | Fix-up migrations: view dropped and recreated for a type change (012); duplicate reader grant then revoke/regrant (018→019); queue capacity redefined (015→016); weight trigger relaxed (023→027); sleep trigger redefined with a method-specific exception (029→030); provenance added afterwards with a backfill default `activity-v1` (033) | 012, 016, 019, 020, 027, 030, 033 |
| 2 | `health` schema and `schema_migrations` are created by runner code, not by a migration | legacy: app/database.py:42-43 |
| 3 | `exact_observations` is `SELECT *` (column list frozen at creation) and does not filter `origin`, so `estimated`/`patient_reported` rows with `=` and `valid` would be included (unverified whether such rows exist) | 012 |
| 4 | Personal constant in schema: weight unit range hard-coded in a CHECK and in code | 027; legacy: app/weight_stats.py:28 |
| 5 | `method_version` not in the PK: `activity_hours`, `workout_heart_rate`; `activity_days` has no method column; activity reads ignore method (constant `activity-v1`) | 031, 033, 034; legacy: app/activity_stats_read.py:135 |
| 6 | Old-method rows are never deleted. Refreshes delete only the current `METHOD`, so superseded rows stay in sleep, weight, BP and heart-rate tables. | legacy: app/sleep_stats.py:196, app/weight_stats.py:73, app/bp_stats.py:107, app/heart_rate_stats.py:73 |
| 7 | Activity FK cascade gap: `activity_day_evidence`, `activity_hours`, `activity_hour_evidence`, `activity_workout_evidence` and `workout_heart_rate` reference their parents without `ON DELETE CASCADE` (other stats tables cascade). With the single-bundle rule, replacing activity data needs manual ordered deletes. | 031–034 |
| 8 | Missing FK indexes: `quality_issues.source_file_id/record_id`; `medication_orders`, `pharmacy_items`, `intake_laboratory_results` `.document_id`; `intake.decisions`/`review_cards` (`document_id`,`revision`); `assay.mapping_versions.evidence_result_id`; `observation_id` in `weight_days`, `weight_samples`, `heart_rate_samples`, `sleep_*_observations`; `bp_measurements` `systolic_id`/`diastolic_id`/`pulse_id`; `record_id` in every activity table and `workout_heart_rate` | various |
| 9 | Redundant index: `provenance_record(record_id)` duplicates the prefix of `observation_sources_record(record_id, observation_id)` | 001, 028 |
| 10 | Unbounded JSONB: `source_records.payload`, `observations.flags` (type unchecked), `quality_issues.detail`, `import_runs.summary`, `intake.proposals.payload`, `accepted_intakes.payload`, all `evidence` columns, `activity_workouts.raw_values`, `workout_heart_rate.samples`/`source_lines`, `*_imports.counts`. Only `assay.mapping_versions.payload` is size-bounded. | — |
| 11 | Missing CHECKs: `source_files.source_status`, `kind`; `documents.kind`; `bp_measurements.ingest_source`, `source_type`, `pulse_unit_status`, origins; `weight_days.source_type`, `ingest_source`; offset formats (`recorded_offset`, `timezone_name`); `unit IS NOT NULL` when `unit_status='confirmed'`; `method_version` length on most stats tables | — |
| 12 | Inconsistent naming: day columns `sleep_day`/`weight_day`/`bp_day`/`heart_day`/`activity_day`; `value` vs `value_num`; three offset encodings; `method_version` vs `mapping_version`; unit-basis vocabularies differ (`source`/`operator-range-kg-v1`, `source-confirmed`/`operator-approved`, `operator-mmhg-v1`); actor length 200 vs 120; mixed index naming | — |
| 13 | Over-privileged logins: migrator (schema owner) runs routine refreshes, imports and the job worker; reviewer_ui (web) can INSERT/UPDATE clinical tables even for read-only pages | §3 |
| 14 | `ops.jobs.kind` covers only medical jobs, so wellbeing refresh and import cannot be queued | 015 |
| 15 | `import_runs` is not linked to the files and records it created | 001 |
| 16 | Trigger validation reads `health.observations` per inserted row; cost grows with refresh volume (unverified impact) | 021–034 |
| 17 | Database name `health_assistant` and the subject key `local` are hard-coded in init SQL and functions | 01-roles.sql, 018, 022, 026, 031 |

## 6. Target Baseline Changes

One baseline file replaces 001–034. Forward migrations start after it, and the runner
keeps checksum enforcement. The baseline contains no personal values and works on an
empty database: only the `local` subject row is seeded.

| Change | Status |
|---|---|
| Squash 001–034 into one generalized baseline; drop the legacy migrations; the baseline creates `health` and `schema_migrations` itself | decided |
| Remove the 027 range CHECK and the code constant. Unverified wellbeing units default to the canonical metric unit with `unit_basis='default'`. Body weight is always kg. See wellbeing.md §7. | decided |
| New `health_wellbeing_writer` login (name proposed): SELECT on `health` evidence tables, INSERT on `source_files`/`source_records` for activity evidence, DML on `wellbeing_stats`; no DDL, no ownership. It replaces migrator for refreshes and activity imports. | decided |
| New schema `access` with `access.principals(identity TEXT PK normalized lower-case, role CHECK IN ('admin','user','reader'), created_at, created_by)` and an audit of changes; written only by admin routes | decided (columns proposed) |
| Split the web login into a read-only login for reader-role requests (as for `health_reader`) and a writer login for admin/user actions | proposed |
| Run the job worker as a non-owner role; add wellbeing refresh and import job kinds to `ops.jobs` | proposed |
| `exact_observations` with an explicit column list and `origin` restricted to measured origins (decide the set) | proposed |
| `method_version` in every derived-table PK; activity tables gain it; refresh deletes or archives superseded methods; reads keep filtering the current method | proposed |
| `ON DELETE CASCADE` on all activity child FKs, plus a defined replace-bundle procedure | proposed |
| Add the FK indexes in §5 #8 and drop `provenance_record` | proposed |
| CHECKs for the enumerations in §5 #11; one offset encoding (`utc_offset_minutes INTEGER`) in new tables; one day-column name (`day`) in stats tables; a unified unit-basis vocabulary (`source`, `profile-rule`, `operator-approved`) | proposed |
| Size bounds (`octet_length`) and `jsonb_typeof` checks on JSONB columns; move per-workout HR samples to rows or bound array length | proposed |
| Database name and subject key become parameters of role init and the bootstrap | proposed |
| Link `import_runs` to `source_files` (`import_run_id`) | proposed |

## 7. Performance: Slow Graph Fetches

The dashboards read small derived tables: at most about one row per day per series
(`_range` caps a request at 3661 days and 400 buckets; legacy: app/sleep_stats_read.py:31-46).
Each candidate below is **to verify with EXPLAIN (ANALYZE, BUFFERS) on real data**.

| # | Candidate | Location | Suggested change |
|---|---|---|---|
| P1 | New database connection with password authentication on every request; no pool | legacy: app/database.py:13-33; every `*_stats_read.py` function | Connection pool per login in the web backend |
| P2 | Activity `ELIGIBLE_DAYS` runs a correlated `EXISTS` over evidence → `source_records` → `source_files` for every day row. A graph request evaluates it 3 times (source discovery, summary, buckets), plus the `WORKOUTS` join for the breakdown. The insert trigger already enforces this condition. | legacy: app/activity_stats_read.py:11-22, 46-69, 86-93, 121-130 | Store an eligibility flag at import, or drop the redundant re-check; one query per request; per-source/month summary table |
| P3 | Source-discovery queries `GROUP BY`/`DISTINCT` over every source and method in the range before the selected series is read | legacy: app/sleep_stats_read.py:57-63; app/weight_stats_read.py:39-46; app/bp_stats_read.py:38-45; app/heart_rate_stats_read.py:18-24; app/activity_stats_read.py:86-93 | Small per-metric series catalogue table (source, method, first/last day), or cache it per request |
| P4 | Bucket queries filter `source_key`, `method_version` and a day range, but PKs lead with (`subject_key`, day). `heart_rate_days_range` omits `method_version`; `bp_source_time` is keyed on `measured_at`, not `bp_day`. | legacy: app/sleep_stats_read.py:72-82; app/weight_stats_read.py:54-62; app/heart_rate_stats_read.py:31-40; app/bp_stats_read.py:53-69,76-81 | Index (`subject_key`,`source_key`,`method_version`,day) on each derived table, INCLUDE the selected columns |
| P5 | Superseded-method rows (§5 #6) stay in the same tables and inflate P3/P4 scans | refresh modules cited in §5 #6 | Delete or archive old methods; partial index `WHERE method_version = current` |
| P6 | BP buckets: the CTE `scoped` is referenced twice (materialized), then self-joined on (`bucket_start`,`measured_at`); a separate extent query rescans the range | legacy: app/bp_stats_read.py:53-81 | Single window-function query (`row_number() OVER (PARTITION BY bucket ORDER BY measured_at DESC)`) |
| P7 | BP day detail runs about 7 history-wide queries per source (latest, current, 4 extrema) | legacy: app/bp_stats_read.py:110-136 | Precompute per-source extrema and latest at refresh |
| P8 | Agent wellbeing summaries aggregate raw `health.observations` with a provenance join per row over large date ranges; the partial index (`metric`,`collection_date`) lacks `is_preferred` | legacy: app/medical_tools.py:60,70 | Serve from stats tables where possible; partial index including `is_preferred`; drop the per-row provenance join for counts |
| P9 | The UI may issue several requests per graph (series, then day detail) (unverified) | see [web-app.md](web-app.md) | Batch endpoint, or client-side caching |

## 8. Target: Multiple Subjects (decided)

The baseline supports several subjects (people). Bootstrap creates one default subject,
and existing data is loaded into it.

| Change | Detail |
|---|---|
| `health.subjects` | `subject_key` (PK, slug), `display_name`, `is_default` (exactly one row true; enforced by a partial unique index), `home_timezone` (IANA, used by wellbeing defaults), `created_at` |
| Top-level ownership | Tables without a `subject_key` today gain one (NOT NULL, FK): `source_files`, `import_runs`, `intake.documents`, the activity import tables. Child tables inherit the subject from their parent. Where a child could point at a parent of another subject, a composite FK `(parent_id, subject_key)` makes that impossible. |
| Global definitions | Assay mappings stay global (shared definitions). Their applications are per subject through the lab result they apply to. `ops.jobs` gains a nullable `subject_key` (NULL = system job). |
| No literal subject | Functions and queries take the subject as a parameter. A test fails if the literal default key appears in application SQL. |
| Profile | `wellbeing_profile` becomes a shared `profile` schema used by clinical and wellbeing views, keyed by subject (already true today), with `home_timezone` on the subject. Revision conflicts are per subject. |
| Access | `access.principals` gains `subject_key`. It is NULL only for `admin`, which means all subjects. `user` and `reader` require a subject. |
| Agent | The medical API token is bound to a subject (default subject unless configured). MCP tools never take a subject from the model. |
| Bundles | Bundles carry data per subject. Import maps the bundle's subject to a target subject, which defaults to the default subject. |
| Row-level security | Proposed, later: PostgreSQL RLS keyed on a per-transaction `app.subject` setting, as a second layer under the backend's subject scoping |

## 9. Baseline Definition (decided)

This section is the definition that `src/db/schema/001_baseline.sql` implements. It applies
§6 and §8 and wellbeing.md §7. Where this section conflicts with earlier "proposed" rows,
this section wins.

### 9.1 Schemas

| Schema | Contents | Legacy origin |
|---|---|---|
| `health` | subjects, source files and records, observations and provenance, quality issues, import runs, documents, filed intake results (accepted intakes, medication orders, pharmacy, intake lab results), deletion receipts, `schema_migrations` | `health` |
| `intake` | uploads, proposals, decisions, review cards and intents (kept for existing data; the intake service is rebuilt later) | `intake` |
| `assay` | reviewed assay mappings and applications | `assay` |
| `wellbeing` | derived daily stats (sleep, weight, BP, heart rate) and primary activity data | `wellbeing_stats` |
| `profile` | per-subject revisioned profile: birth date, height, activity goals (muscle mass removed by `003_profile_without_muscle_mass`; it is a body measurement, wellbeing.md §8) | `wellbeing_profile` |
| `access` | web principals and their audit | new |
| `ops` | job queue and job audit; backup history `ops.backups` (005, not carried in bundles) | `ops` |

### 9.2 Database logins

All are prefixed `health_`. Passwords come from per-service secret files. No login is a superuser.

| Login | Purpose | Privileges |
|---|---|---|
| `health_migrator` | Owns every schema and object; applies migrations; loads bundles at bootstrap | Owner |
| `health_agent` | Medical API and MCP for the agent | Read-only (`default_transaction_read_only`): clinical and wellbeing evidence, documents, `wellbeing`, `profile`. No `intake`, `ops`, `access`. |
| `health_web_read` | Web requests from `reader` and `user` for reads; principal lookup | Read-only: everything the UI shows, plus SELECT on `access.principals` |
| `health_web_write` | Web writes for `user` and `admin` | Only `EXECUTE` on `SECURITY DEFINER` write functions (profile, jobs, deletion, intake decision, principals, subjects), plus the SELECTs those flows need. No direct DML. |
| `health_stats_writer` | Stats refresh and job worker | SELECT on `health`, `profile`; DML on `wellbeing` derived tables; `ops` job state transitions through functions |

The legacy logins `importer`, `intake`, `reviewer` and `reviewer_ui` are not created. The
rebuilt intake and importers will add their own logins in later migrations.

### 9.3 Subjects

- `health.subjects`: `subject_key` (slug PK), `display_name`, `is_default` (exactly one true, through a partial unique index), `home_timezone` (IANA name, default `UTC`), `created_at`.
- The baseline seeds one subject: `default`, display name `Default`, `is_default=true`. Bundle import maps the bundle's subject to it.
- `subject_key NOT NULL` with an FK on every subject-owned top-level table: `source_files`, `import_runs`, `documents`, `intake.documents`, and all `wellbeing` and `profile` tables. `ops.jobs.subject_key` is nullable (system jobs).
- Child rows carry `subject_key` with composite FKs `(parent_id, subject_key) → parent(id, subject_key)`. This applies to `source_records`, `observations`, `observation_sources` (to both sides), stats evidence links and intake children. Cross-subject links are therefore impossible.
- No function or view hard-codes a subject.

### 9.4 Evidence and values

- `observations.origin` vocabulary is unchanged. `exact_observations` has an explicit column list and includes only `evidence_domain='clinical'`, `qualifier='='`, numeric, preferred, valid, `unit_status='confirmed'`, `origin IN ('clinical','device','manual')`.
- Wellbeing derived rows carry `unit` and `unit_basis IN ('source','default')`. Body weight is always kg. Other canonical units: mmHg (BP), bpm (heart rate), kcal (move), min (exercise), count (steps).
- Every derived table has `method_version` in its primary key. A refresh replaces all rows for its range, whatever their method.
- Day column is named `day`. Offsets are `utc_offset_minutes INTEGER CHECK (BETWEEN -840 AND 840)`, plus `offset_assumed BOOLEAN` where the home timezone was used.
- Flags column on derived rows: `flags TEXT[]` from a fixed vocabulary (`partial`, `overlap_resolved`, `tie_averaged`, `tie_resolved` (004), `offset_assumed`, `split_at_midnight`, `low_coverage` and `inputs_discarded` (006; sleep no longer sets `partial`), …), checked against a list.
- `004_wellbeing` adds `ingest_source = 'manual_entry'` (manual body measurements), the derived tables `resting_heart_rate_days`, `spo2_days`, `spo2_samples`, read indexes on `(subject_key, source_key, day)` and `wellbeing.add_body_measurement()` (wellbeing.md §9).

### 9.5 Data carried in the bundle vs. rebuilt

| Carried (primary) | Rebuilt after load (derived) |
|---|---|
| `health.*` except `schema_migrations`; `intake.*`; `assay.*`; `profile.*`; `wellbeing.activity_*` and `workout_heart_rate` (mapped to new column names); `ops.jobs`/`job_events` (history) | `wellbeing` sleep, weight, BP and heart-rate tables, recomputed with the new rules |

### 9.6 Integrity and size rules

- FK columns are indexed. The redundant `provenance_record` index is dropped.
- Enumerated text columns have CHECKs.
- JSONB has a type check (`jsonb_typeof`) and a size bound on `octet_length(col::text)`. Bounds are well above observed maxima: source payload 1 MiB, flags/detail 16 KiB, proposal payload 256 KiB, workout raw values 64 KiB, workout HR samples 1 MiB.
- Actor and audit columns allow 320 characters (an email address plus a method prefix).
- Advisory lock ids come from one registry table, `ops.lock_ids` (name → id), so no two features share an id.

### 9.7 Access

- `access.principals`: `id`, `auth_method` (`google`), `identity` (lower-case email, unique per method), `role` (`admin`|`user`|`reader`), `subject_key` (NULL only when the role is `admin`), `enabled`, `created_at/by`, `updated_at/by`.
- `access.principal_events` is an append-only audit of every change.
- All writes go through `SECURITY DEFINER` functions granted to `health_web_write`. The local administrator is not stored.
