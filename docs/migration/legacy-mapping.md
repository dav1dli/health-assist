# Legacy to Baseline Mapping (temporary)

**Temporary.** Used only by `bundle export-legacy` during the migration from the legacy app
([README.md](README.md)); removed at cutover.

This file maps the legacy schema (state after legacy migrations 001–034) to the baseline
in `src/db/schema/001_baseline.sql`. It is the contract for the bundle exporter (reads the
legacy database) and the bundle importer (loads the baseline). Scope and rules come from
[reference/data-model.md](../reference/data-model.md).

## 1. General rules

| Topic | Rule |
|---|---|
| Subject | Every legacy row belongs to subject `'local'`. The exporter writes it as `'default'`, the bundle's only subject. The importer maps it to the target subject (default: the subject with `is_default`, seeded as `'default'`). Tables that had no `subject_key` get the target subject. |
| Schema renames | `wellbeing_stats` → `wellbeing`; `wellbeing_profile` → `profile`. `health`, `intake`, `assay`, `ops` keep their names. New: `access` (empty after load). |
| Day columns | `sleep_day`, `weight_day`, `bp_day`, `heart_day`, `activity_day` → `day`. |
| Identity ids | Ids are preserved, so every FK stays valid. Insert with `OVERRIDING SYSTEM VALUE`, then `setval` each identity sequence to `max(id)` (tables: `health.import_runs`, `source_files`, `source_records`, `observations`, `documents`, `medication_orders`, `pharmacy_items`, `intake_laboratory_results`, `intake.decisions`, `intake.review_intents`, `ops.job_events`, `profile.*` `revision`). |
| Load order | Parents before children: subjects (seed exists) → `import_runs` → `source_files` → `source_records` → `observations` → `observation_sources` → `quality_issues` → `health.documents` → `intake.documents` → `proposals` → `decisions` → `review_cards` → `review_intents` → `accepted_intakes` → `medication_orders`, `pharmacy_sales` → `pharmacy_items`, `intake_laboratory_results` → `document_deletions` → `assay.*` → `profile.*` → `wellbeing.activity_sources` → activity days/hours/workouts → their evidence → `workout_heart_rate` → `*_imports` → `ops.jobs` → `ops.job_events`. Load in one transaction as `health_migrator`. |
| Actor columns | Limits grow from 120/200 to 320 characters. Values are copied unchanged. |
| Raw values | Raw units, offsets (`timezone_name`), payloads, flags JSONB on observations, epoch milliseconds, hashes and reference text are copied verbatim. Clinical evidence is never re-normalized. |
| New CHECKs | The baseline adds size and format checks (§6). The exporter's preflight counts rows that break them and stops with a structural error report instead of truncating or rewriting data; the load re-checks every row against the baseline constraints in its transaction. |
| Not carried | `health.schema_migrations` (the runner writes its own rows); all derived wellbeing tables (§4); legacy database roles. |

### 1.1 Offset conversion

Legacy encodes offsets three ways. The baseline uses `utc_offset_minutes INTEGER`
(−840..840) in wellbeing tables.

| Legacy encoding | Where | Conversion |
|---|---|---|
| `±HHMM` text (also accept `±HH:MM`) | `wellbeing_stats.sleep_sessions/sleep_intervals.recorded_offset`, `bp_measurements.timezone_name`, `health.observations/source_records.timezone_name` | `sign × (HH × 60 + MM)`; valid only if `MM < 60` and the result is within ±840. Anything else is "missing". |
| minutes integer | `activity_hours`, `activity_workouts` `.utc_offset_minutes` | Copied as is; `offset_assumed = false`. |

Only the stats refresh uses this conversion: sleep and BP tables are rebuilt, not carried.
A missing offset falls back to the subject's `home_timezone` with `offset_assumed = true`
(wellbeing.md §7). `health.*.timezone_name` stays as raw text and is never converted.

### 1.2 Unit basis

| Legacy value | Legacy table | Baseline value |
|---|---|---|
| `source-confirmed` | `activity_sources.unit_basis` | `source` |
| `operator-approved` | `activity_sources.unit_basis` | `default` |
| `source` | `weight_days.unit_basis`, BP `*_basis` | `source` (rebuilt) |
| `operator-range-kg-v1` | `weight_days.unit_basis` | `default` (rebuilt; the range rule is removed) |
| `operator-mmhg-v1` | BP `systolic_basis`/`diastolic_basis` | `default` (rebuilt) |

### 1.3 Flags

Legacy `quality_flags JSONB` arrays and `partial BOOLEAN` columns on carried activity tables
become `flags TEXT[]`: the array elements in order, plus `'partial'` appended when
`partial = true` (and not already present). Allowed values are listed in
`wellbeing.valid_flags()`; the known legacy values (`conflicting_snapshots`,
`missing_or_invalid_source_value`, `source_merged_fields`, `source_merged_steps`,
`source_merged_calorie`) are included. Any other value is a structural error.

## 2. `health`

### `health.subjects`
| Legacy | Baseline |
|---|---|
| `subject_key` (`'local'`) | not carried; the seeded `'default'` row (or the import target) is used |
| `description` | dropped (the target subject keeps its `display_name`) |
| — | new: `display_name`, `is_default`, `home_timezone` (`UTC`), `created_at/by`, `updated_at/by` |

### `health.import_runs`
| Legacy | Baseline |
|---|---|
| `id`, `started_at`, `completed_at`, `status`, `summary` | same |
| — | new `subject_key` = target subject |

### `health.source_files`
| Legacy | Baseline |
|---|---|
| `id`, `path`, `sha256`, `bytes`, `kind`, `imported_at`, `evidence_domain`, `ingest_source`, `source_status`, `duplicate_of`, `source_error`, `record_count` | same |
| — | new `subject_key` = target subject |
| — | new `import_run_id` = NULL (the legacy schema had no link) |

`path` is now unique per subject, not globally. `kind` and `source_status` must match
`^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$`.

### `health.source_records`
All columns copied (`id`, `source_file_id`, `record_key`, `record_hash`, `type_code`,
`device_code`, `source_code`, `source_version`, `collection_date`, `collection_local`,
`timezone_name`, `start_at`, `end_at`, `time_precision`, `payload`, `record_index`,
`native_id`, `record_version`, `start_epoch_ms`, `end_epoch_ms`). `subject_key` `'local'`
→ target. New bound: `payload` is an object or array of at most 1 MiB.

### `health.observations`
All columns copied (`id`, `semantic_key`, `metric`, `value_num`, `value_text`,
`qualifier`, `unit`, `raw_unit`, `unit_status`, `origin`, `quality_status`,
`reference_text`, `collection_date`, `collection_local`, `timezone_name`, `start_at`,
`end_at`, `time_precision`, `is_preferred`, `device_code`, `source_code`, `flags`,
`evidence_domain`, `ingest_source`, `series_key`, `version`, `start_epoch_ms`,
`end_epoch_ms`). `subject_key` → target. `semantic_key` is now unique per subject.
`flags` stays JSONB (raw source flags; object or array, ≤16 KiB).

### `health.observation_sources`
| Legacy | Baseline |
|---|---|
| `observation_id`, `record_id` | same |
| — | new `subject_key` = target (must equal both sides' subject) |

### `health.quality_issues`
Columns copied (`issue_key`, `source_file_id`, `record_id`, `code`, `detail`,
`evidence_domain`, `ingest_source`); new `subject_key` = target. A scalar `detail` must be
wrapped by the exporter as `{"value": <scalar>}` (type check: object or array, ≤16 KiB).

### `health.documents`
Columns copied (`id`, `source_file_id`, `kind`, `content`, `trust_note`, `updated_at`);
`subject_key` → target.

### `health.accepted_intakes`, `medication_orders`, `pharmacy_sales`, `pharmacy_items`, `intake_laboratory_results`
All columns copied; each gains `subject_key` = target. New bounds: `payload` ≤256 KiB
object; `evidence` ≤64 KiB object; text lengths (`drug_name`, `product_name`,
`test_name` ≤500; `result_text`, `schedule_text`, `indication_text`, `reference_text`
≤2000).

### `health.document_deletions`
All columns copied (`document_id`, `filed_document_id`, `source_file_id`, `source_sha256`,
`deleted_by`, `reason`, `deleted_at`); new `subject_key` = target.

### `health.exact_observations` (view)
Not carried. Redefined with an explicit column list and `origin IN ('clinical','device','manual')`.
Legacy rows with `origin` `estimated`, `patient_reported` or `unknown` that were visible
before are no longer pooled.

### `health.schema_migrations`
Not carried.

## 3. `intake` and `assay`

| Table | Mapping |
|---|---|
| `intake.documents` | all columns copied; new `subject_key` = target. `sha256` is now unique per subject. New bound: `pages` ≤2 MiB. |
| `intake.proposals` | all columns copied; new `subject_key`. `payload` ≤256 KiB object. |
| `intake.decisions` | all columns copied; new `subject_key`. |
| `intake.review_cards` | all columns copied; new `subject_key`. |
| `intake.review_intents` | all columns copied; new `subject_key`. |
| `assay.mapping_versions`, `mapping_decisions`, `mapping_revocations`, `result_applications`, `application_revocations` | all columns copied unchanged (global definitions, no subject). |
| `assay.active_applications` (view) | not carried; gains a `subject_key` column (the result's subject). |

## 4. `wellbeing_stats` → `wellbeing`

### 4.1 Rebuilt after load (not carried)

`sleep_days`, `sleep_sessions`, `sleep_intervals`, `sleep_session_observations`,
`sleep_interval_observations`, `weight_days`, `weight_samples`, `bp_measurements`,
`heart_rate_days`, `heart_rate_samples`. After load, queue `refresh_wellbeing` jobs
(`{"metric":"all"}`) for the target subject. Column changes, for reference:

| Legacy | Baseline |
|---|---|
| `sleep_day`/`weight_day`/`bp_day`/`heart_day` | `day` |
| `sleep_days.partial` | flag `partial` in `flags` |
| `sleep_sessions/intervals.recorded_offset` | `utc_offset_minutes` + `offset_assumed` |
| `weight_days.ambiguous` (value NULL) | removed: tied values are averaged, flag `tie_averaged`, `observation_id` NULL |
| `weight_days.unit_status` | removed; `unit` is always `kg`, `unit_basis` `source`/`default` |
| `bp_measurements.timezone_name` | `utc_offset_minutes` + `offset_assumed` |
| `bp_measurements.pulse_unit_status` | `pulse_basis` (`source`/`default`) |
| — | new `unit` (`mmHg`, `bpm`, `kg`), `flags` on every day/measurement table |
| `heart_rate_days.unit_status` | `unit_basis` |
| — | `heart_rate_samples.value_num` (sample value stored with the link) |

### 4.2 Carried (primary)

#### `activity_sources`
| Legacy | Baseline |
|---|---|
| `subject_key` | target |
| `source_key`, `device_code`, `source_code` | same |
| `mapping_version` | `method_version` |
| `unit_basis` | mapped per §1.2 |

#### `activity_days`
| Legacy | Baseline |
|---|---|
| `subject_key` | target |
| `source_key`, `metric`, `unavailable_reason`, `refreshed_at` | same |
| `activity_day` | `day` |
| `value` | `value_num` |
| `partial`, `quality_flags` | `flags` (§1.3) |
| — | new `unit`: `move`→`kcal`, `exercise`→`min`, `steps`→`count` |

The series' method is `activity_sources.method_version` (no per-row method column).

#### `activity_day_evidence`
`activity_day` → `day`; other columns same; subject → target.

#### `activity_hours`
| Legacy | Baseline |
|---|---|
| `subject_key` | target |
| `source_key`, `metric`, `start_at`, `end_at`, `utc_offset_minutes`, `record_id` | same |
| `activity_day` | `day` |
| `value` | `value_num` |
| `method_version` | same (now part of the PK); legacy rows may carry the backfill value `activity-v1` — copy as is |
| `partial`, `quality_flags` | `flags` (§1.3) |
| — | new `unit` (as for days), `offset_assumed = false` |

The FK now points at `activity_sources` instead of `activity_days`, because hourly rows
come from a separate import method.

#### `activity_hour_evidence`
`activity_day` → `day`; new `method_version` copied from the parent hour row (join on
subject, source, day, metric, start_at); other columns same.

#### `activity_workouts`
| Legacy | Baseline |
|---|---|
| `subject_key` | target |
| `source_key`, `workout_key`, `start_at`, `end_at`, `utc_offset_minutes`, `activity`, `duration_ms`, `calories_kcal`, `steps`, `distance_m`, `average_pulse`, `raw_values`, `record_id` | same (`raw_values` ≤64 KiB object) |
| `activity_day` | `day` |
| `quality_flags` | `flags` (§1.3) |
| — | `offset_assumed = false` |

#### `activity_workout_evidence`
Columns same; subject → target.

#### `workout_heart_rate`
Columns same (`source_key`, `workout_key`, `record_id`, `method_version`, `source_lines`,
`samples`, `excluded_count`); subject → target. `method_version` is now part of the PK.
`source_lines` and `samples` must be arrays of at most 1 MiB each.

#### `activity_imports`, `activity_hour_imports`, `workout_heart_rate_imports`
Columns same (`bundle_sha256`, `method_version` where present, `imported_at`, `counts`);
new `subject_key` = target. `counts` ≤16 KiB object.

## 5. `wellbeing_profile` → `profile`

| Legacy table | Baseline table | Changes |
|---|---|---|
| `entries` | `profile.entries` | `subject_key` → target; other columns same (`revision`, `kind`, `birth_date`, `height_cm`, `effective_date`, `recorded_at`, `recorded_by`) |
| `muscle_mass_entries` | `profile.muscle_mass_entries` | `subject_key` → target; other columns same |
| `activity_goal_entries` | `profile.activity_goal_entries` | `subject_key` → target; other columns same |

The write functions now take the subject as their first parameter
(`add_entry(subject, kind, birth, height, effective, expected, actor)`, etc.). Results and
optimistic-concurrency semantics are unchanged; the expected revision is per subject and
per table.

## 6. `ops`

### `ops.jobs`
| Legacy | Baseline |
|---|---|
| `id`, `state`, `requested_by`, `reason`, `requested_at`, `started_at`, `finished_at`, `error_code` | same |
| `kind` `database_check` | `database_check` |
| `kind` `validate_medical` | `validate_clinical` |
| `kind` `import_medical` | `import_clinical` |
| — | new `subject_key` = NULL (legacy jobs were system-wide) |
| — | new `params` = `{}` |

New kind `refresh_wellbeing` with `params {"metric": all|sleep|weight|blood_pressure|heart_rate, "start", "end"}`.

### `ops.job_events`
All columns copied unchanged.

### `ops.lock_ids` (new)
Seeded by the baseline; not carried. Legacy ids are kept except BP refresh, which moves
from the id shared with activity goals to its own id (`bp_refresh`).

## 7. Functions and triggers

| Legacy | Baseline |
|---|---|
| `health.delete_filed_document(target_id, …)` | `health.delete_filed_document(subject, target_id, …)`; same snapshot checks |
| `ops.request_job(id, kind, actor, reason)` | `ops.request_job(id, kind, subject, params, actor, reason)` |
| `ops.cancel_job(id, actor, reason)` | same signature |
| worker SQL in `operations.run_next` (as migrator) | `ops.recover_interrupted_jobs`, `ops.start_next_job`, `ops.finish_job` (as `health_stats_writer`) |
| `wellbeing_profile.add_*` | `profile.add_*` with a subject parameter |
| — | `health.create_subject`, `update_subject`, `set_default_subject`; `access.create_principal`, `update_principal` |
| `wellbeing_stats.validate_*` triggers | `wellbeing.validate_*`; subject checks moved to composite FKs; the sleep trigger's method-specific exception and Huawei-only ingest/value checks removed; offset comparisons use `utc_offset_minutes` |

## 8. Roles

| Legacy login | Baseline |
|---|---|
| `health_migrator` | `health_migrator` (owner, migrations, bundle load) |
| `health_reader` | `health_agent` (agent API/MCP) |
| `health_reviewer_ui` | `health_web_read` (reads) and `health_web_write` (writes through functions) |
| `health_importer`, `health_intake`, `health_reviewer` | not created; rebuilt intake and importers add their own logins later |
| — | `health_stats_writer` (refresh and job worker) |
