# Wellbeing domain

Scope: device/app wellbeing data (sleep, weight, blood pressure, heart rate, activity) as distinct from clinical evidence.
Covers the legacy import pipelines (Huawei SQLite bundle, activity rings/workouts, activity hours, workout heart rate),
the derived `wellbeing_stats` tables and their refresh rules, the read API and UI views, the revisioned
`wellbeing_profile`, read-path performance, and known issues with target changes.
In the new repo, wellbeing data is seeded only from the private bootstrap bundle. Importing new Huawei exports is
deferred. The pipelines are described here so they can be rebuilt.

## 1. Domain overview and separation from clinical evidence

| Mechanism | Behavior | Legacy |
|---|---|---|
| `evidence_domain` column | `health.source_files`, `health.observations` and `health.quality_issues` carry `evidence_domain IN ('clinical','wellbeing')` and `ingest_source IN ('reviewed_medical','huawei_health_export')`. Defaults are clinical/reviewed. | `database/migrations/010_huawei_source_ingestion.sql` |
| Clinical-only view | `health.exact_observations` filters `evidence_domain='clinical'`, so clinical summary tools cannot see wellbeing rows. | migration 010, 012 |
| Separate agent tools | `wellbeing_coverage`, `wellbeing_history` and `wellbeing_summary` (MCP and `/v1/wellbeing/*`) read only `evidence_domain='wellbeing'`. Clinical `coverage`/`history` filter `'clinical'`. Tool text says that wellbeing samples are not clinical measurements. | `app/medical_tools.py:27-74`, `app/mcp_service.py:46,78-94`, `app/api.py:243-256` |
| Derived data in its own schemas | `wellbeing_stats.*` holds derived summaries and `wellbeing_profile.*` holds user-entered profile data. Insert triggers reject evidence links that point at non-wellbeing rows. | migrations 021-034 |
| Agent visibility | Hermes tools read raw wellbeing observations only. No tool exposes `wellbeing_stats` or `wellbeing_profile`. Only the reviewer UI API reads them. | grep: only `app/*_stats*.py`, `reviewer_api.py` |
| No clinical equivalence | A wellbeing BP or weight value is never merged with a clinical value. BP and BMI categories are labelled "not a diagnosis". | `app/bp_reference.py:1`, `app/weight_stats_read.py:14` |

Single subject: every row uses `subject_key='local'`.

## 2. Import pipelines

### 2.1 Upstream source

A Huawei Health export (JSON category folders) was normalized **outside this repo** into a mixed SQLite store. That
store also holds reviewed clinical documents. Its observation vocabulary (`body_weight`, `sleep.session`,
`sleep.stage`, `blood_pressure.*`, `heart_rate.*`, `ecg.mean_heart_rate`), unit mapping, `unit_status`,
`quality_status`, `is_preferred` and `flags` were produced upstream. The legacy repo copies them and does not derive
them (the upstream normalizer is unverified). `scripts/inspect_huawei_snapshot.py` runs a read-only preflight over an
export, but no importer uses it.

### 2.2 Huawei SQLite bundle (`import-huawei`, `validate-huawei`)

| Step | Behavior | Legacy |
|---|---|---|
| Build | `scripts/create_huawei_bundle.py build --source <sqlite>` makes a SQLite backup copy. It deletes non-allowlisted `source_files` and their records, observations and links. It also deletes quality issues that are not linked to selected rows, all `documents`, all `import_runs`, and all metadata except `schema_version`. Then it checks FKs, writes a `huawei_bundle_manifest` table with row counts, and runs VACUUM. Output is a `.tar.gz` holding `huawei-import.sqlite`, `manifest.json` (sha256 and bytes of the DB) and `import-huawei.sh`, plus a `.sha256` sidecar. Files are written with mode 0600 and O_EXCL, and the bundle is not encrypted. | `scripts/create_huawei_bundle.py:56-107,163-215` |
| Category filter | Allowlist of 8 generic Huawei export category folder names plus **one category named after a single specific export**. Known clinical categories are explicitly excluded. Any other category aborts the build. | `create_huawei_bundle.py:14-28`, `app/ingestion/huawei.py:22-32` |
| Archive checks | Exactly 3 members, no absolute paths or `..`, ≤3 GiB unpacked, DB hash and length match the manifest. | `create_huawei_bundle.py:139-160` |
| Operator script | Runs verify-extracted, starts postgres, takes a backup, stops hermes/api, migrates, then `import-huawei`, `validate-huawei`, `validate` and tests. | `scripts/import_huawei_bundle.sh` |
| Open | Opens SQLite read-only (`query_only`), checks integrity and schema_version=1. The manifest must match scope and format, counts must equal the manifest, categories must be in the allowlist, there must be no documents, and FKs and per-file record counts must be consistent. | `huawei.py:77-139` |
| Write | Role `importer`, one transaction, `pg_advisory_xact_lock(72419303)`, and a `health.import_runs` row. Writes, in order: source_files (path `huawei/<path>`, domain wellbeing), source_records (`record_key='huawei:<index>'`, batches of 750), observations (`semantic_key=digest([ingest_source, upstream_key])`, batches of 1000), observation_sources (batches of 25k, joined by path/record_key/semantic_key), quality_issues (issue_key digest; detail keeps the upstream key). | `huawei.py:301-451` |
| Idempotence | Every insert uses `ON CONFLICT DO NOTHING`. Each batch is then re-read and compared column by column; any difference raises "previously imported ... differs". The final DB counts for `ingest_source='huawei_health_export'` must **equal** the bundle counts, and no observation may lack a source link. In effect, only one Huawei bundle can ever be present. | `huawei.py:207-217,325-335,351-361,440-448` |
| Validate | Re-opens the bundle and compares counts and per-file metadata (reader role). Checks semantic_key format and quality-issue provenance. | `huawei.py:464-514` |
| Provenance | Keeps file sha256/bytes/status/duplicate_of/error/record_count, plus record hash, index, native_id, version, type/device/source codes, raw payload JSONB and epoch ms. Observation `flags` keep upstream flags plus `huawei_source_semantic_key`. | `huawei.py:220-283` |
| Units/quality | `unit`, `raw_unit`, `unit_status` and `quality_status` are copied verbatim. No conversion is applied. Booleans and non-finite numbers are rejected. | `huawei.py:167-178,270-273` |

Timestamps (`_timestamp_fields`): epoch ms become UTC instants. `collection_date` and `collection_local` are derived
**only** when `time_zone` parses as a `±HHMM` offset. Otherwise they stay NULL, and the raw offset string is still
stored in `timezone_name`. `time_precision` is `millisecond` if either bound has a sub-second part, `second`
otherwise, and `unknown` when both bounds are missing (legacy: `app/ingestion/huawei.py:142-164`).

### 2.3 Activity rings and workouts (`import-activity`)

| Aspect | Behavior | Legacy |
|---|---|---|
| Bundle build | `scripts/build_activity_bundle.py --export --output` reads the export folders directly, not SQLite. Folders used: `Health detail data & description` (only `type=300002`; keeps COMMON fields + `samplePoints`) and `Motion path detail data & description` (COMMON fields + `summaryData`; `detailData` dropped and replaced by `detailData_omitted`). `record_hash=digest(full original record)`. Output is canonical JSON, gzip with mtime 0, format `huawei-activity-export-v1`. Limits: file ≤128 MiB, ≤512 files per category, bundle ≤64 MiB. | `app/activity_export.py:12-87` |
| Validation | Exact key sets, sha256 format, unique (category,name,sha), unique record index below `record_count`, only allowed fields, both categories present. | `app/ingestion/activity.py:67-100` |
| Provenance | source_files path `huawei/activity-v1/<sha>/<category>/<name>`, `source_status='activity_selected'`, **`ingest_source='huawei_health_export'`**. source_records `record_key='activity:<index>'`. A missing type/device/source is stored as the literal string `'unknown'`. Inserts use conflict-then-compare. | `activity.py:103-151` |
| Ring derivation | `samplePoints` with key `SPORT_GOAL_ACHIEVEMENT_DATA` are grouped by (device, healthDataSource, local date of the point start). Fields: steps=`stepUserValue`, move=`calorieUserValue`/1000 (cal→kcal), exercise=`durationUserValue` (minutes). A point is `partial` unless it starts at local 00:00 and spans ≥23h59m. If snapshots disagree, value=NULL with `unavailable_reason` and flag `conflicting_snapshots`. Records with nonzero `mergedFlag` or an unknown offset are skipped and counted. | `activity.py:154-257` |
| Workouts | Grouped by (device, dataSource, start, end, offset). Skipped if `mergedFlag` or `mDuplicated` is set, or if duplicate candidates disagree. Activity comes from the (subType, sportType) map → walking/running/cycling/swimming/rowing, else `unclassified` (`other` exists in the CHECK but is never produced). Calories ÷1000. `raw_values` keeps summaryData and unit labels. `workout_key=digest([METHOD,device,source,start,end,offset])`. | `activity.py:19-20,260-324` |
| Source attribution | A workout is attached to the ring `source_key` (basis `operator-approved`) only when the device has exactly one ring source and one workout source and that day's ring offsets equal the workout's offset. Otherwise it gets its own key (basis `source-confirmed`). | `activity.py:280-293` |
| Single-import guard | Role `migrator`, lock 72419331. If `activity_imports` already has a row with the same bundle sha it returns `already_imported`; a row with a different sha raises "reconciliation is required". Status is `partial` if any exclusion counter is nonzero. | `activity.py:327-351` |
| METHOD | `huawei-activity-operator-v1` (stored in `activity_sources.mapping_version`, `activity_imports`). | `activity.py:16` |

### 2.4 Activity hours (`import-activity-hours`)

| Aspect | Behavior | Legacy |
|---|---|---|
| Bundle | Built from health detail `type=12` records plus all `Sport per minute merged data & description` records (full records). Format `huawei-activity-hours-v1`, ≤256 MiB. | `app/activity_hour_export.py` |
| Steps/move | Each `sportDataUserData` interval is expanded into one entry per minute (`sportBasicInfos`). An interval is invalid if it is not minute-aligned, if its length ≠ number of infos, if `mergedFlag` is set, or **if it ends on a different local day than it starts**. An invalid interval excludes the whole (device, source, offset, day). Minutes are summed into local-hour buckets. Rows are written only if the day has one source per (device, offset, day), no per-minute conflicts, exactly one ring candidate, and the hourly total is **within 10%** of the ring daily value. | `app/ingestion/activity_hours.py:69-103,197-222` |
| Exercise | One-minute `EXERCISE_INTENSITY` points are counted per hour. The total must **exactly equal** the ring exercise value, and the ring source_key must be digest(device, healthDataSource). | `activity_hours.py:104-130,225-241` |
| Output | `activity_hours` rows always have `partial=true`, `method_version='huawei-activity-hours-operator-v1'`, and flags `source_merged_*`. Per-hour evidence goes to `activity_hour_evidence`. Any malformed record aborts the whole import (stricter than rings). | `activity_hours.py:179-194,131-132` |
| Guard | `activity_hour_imports` single row, lock 72419332. Writes go to the same `huawei/activity-v1/...` source_files as rings (shared `_file`). | `activity_hours.py:244-265` |

### 2.5 Workout heart rate (`import-workout-heart-rate`)

The bundle (`huawei-workout-heart-rate-v1`) holds, per workout record, `file_sha256`, `record_hash` and the
`detailData` lines starting with `tp=h-r`. On import, each item is matched to exactly one
`activity_workouts`+evidence row by (file sha256, record_hash). Lines must match `tp=h-r;k=<epoch_ms>;v=<bpm>;`,
fall within the workout's [start,end] and have 0<v≤1000. Instants with conflicting values are excluded. A track
with more than 5000 points, or none, is marked unavailable. The import writes `workout_heart_rate` (raw lines and
`[ms,bpm]` samples, excluded_count) with METHOD `huawei-workout-heart-rate-epoch-ms-v1`. The guard is a
single-row `workout_heart_rate_imports` table (which has no method column) and lock 72419334. It depends on the
activity import (legacy: `app/workout_heart_rate.py:96-175`).

### 2.6 Offset parsers (two, inconsistent)

| Parser | Accepts | Used by |
|---|---|---|
| `huawei._offset` | `^[+-]\d{2}\d{2}$`, hours ≤23, minutes ≤59 (so up to ±23:59) | Huawei import, sleep, weight, BP stats (legacy: `app/ingestion/huawei.py:142-152`) |
| `activity._zone` | `[+-]\d{4}`, minutes <60, total ≤840 (±14:00) | activity, hours, heart-rate stats (legacy: `app/ingestion/activity.py:34-40`, `app/heart_rate_stats.py:18`) |
| UI `localHour` | same as `_offset` | sleep timing (legacy: `reviewer-ui/src/sleep-plot.ts:47-55`) |

An offset such as `+1500` is accepted by sleep/weight/BP and rejected by HR/activity. DB CHECKs on activity tables
allow only ±840.

## 3. Metrics

Common refresh pattern for sleep, weight, BP and HR. Each refresh is an explicit CLI call:
`tools refresh-<sleep|weight|bp|heart-rate>-stats --all | --start D --end D` (legacy: `app/cli.py:74-132`). A
refresh covers ≤31 days, uses role `migrator`, `statement_timeout=5s`, and a per-metric advisory lock. It reads
inputs with a `LIMIT N+1` cap (raising if exceeded), deletes the day range for the current METHOD, and inserts. `--all`
computes the history bounds, then runs independently committed 31-day batches (legacy: `app/stats_refresh.py`).
Rows from older METHODs are not deleted; reads filter by the current METHOD. Activity has **no refresh**: its
derived rows are written at import time.

### 3.1 Sleep: METHOD `huawei-stage-session-v3`

- **Inputs**: `sleep.session` (value_text `recorded_sleep_session`) and `sleep.stage` observations with
  unit `interval`, status confirmed, valid and preferred, from ingest_source Huawei. Stage labels:
  DEEP→deep, SHALLOW→light, DREAM→`dream`, WAKE→awake, NOON→`nap`, anything else→unknown (legacy: `app/sleep_stats.py:11-19`).
  "Dream" is the source label and is **not** asserted to be REM. "Nap" is a label, not a sleep stage, and is never
  counted as asleep.
- **Sessions**: grouped per source (device_code, source_code). Rows that share (start_at, recorded offset) are
  merged into one session; its end is the maximum end, and `boundary_variant_count` = distinct ends − 1. Sessions are
  dropped if they have no or an invalid offset, sub-millisecond bounds, or a length over 24h. Any sessions that
  overlap each other are **all** discarded and counted in `conflict_count`. `sleep_day` = local date of the session
  end under its recorded offset (wake day) (legacy: `sleep_stats.py:73-109`).
- **Stages**: a stage is attached to an accepted session only if fully contained. Duplicates are merged by
  (start,end,label,offset). Overlapping stages are all discarded.
- **Day summary**: `session_ms` (sum of accepted sessions), `covered_ms`, `sleep_ms` = deep+light+dream across
  **all** accepted sessions of the wake day (NULL if there is no asleep stage), `awake_ms`, `nap_ms`, `unknown_ms`.
  `partial` is set if anything was discarded, coverage ≠ session time, or any unknown/nap time exists.
  `awakening_count` = asleep→awake→asleep transitions per session, and is NULL when partial (legacy: `sleep_stats.py:127-154`).
- **Main night vs naps**: chosen **in the UI only**. The main session has the most asleep time; ties go to the longer
  recorded session, then the lower ordinal. The hypnogram spans first to last asleep stage. "Include others" widens it
  to the other accepted sessions (legacy: `reviewer-ui/src/sleep-plot.ts:16-45`).
- **Tables**: `sleep_days` → `sleep_sessions` → `sleep_session_observations`; `sleep_intervals`
  (`session_ordinal`) → `sleep_interval_observations` (role stage|session). Triggers check domain, metric and
  bounds containment (migrations 021, 029, 030).
- **Refresh**: day by day. For each day it reads sessions and stages that start in [day−3, day+2) UTC, with caps of
  1000 sessions and 5000 stages per 5-day window. Lock 72419326. `--all` bounds come from session `end_at`
  (legacy: `sleep_stats.py:158-267`).

### 3.2 Weight: METHOD `weight-latest-v4`; muscle mass

- **Inputs**: `body_weight`, qualifier `=`, valid and preferred, joined to source records to build `source_type`
  (comma-joined type codes) (legacy: `app/weight_stats.py:53-68`).
- **Exclusions**: missing device/source/type, invalid offset, `collection_date` ≠ local date of start_at,
  value ≤0.
- **Unit rule (legacy)**: an `unverified` value inside a hardcoded operator-chosen kg range is relabelled
  `kg/confirmed` with `unit_basis='operator-range-kg-v1'`. Out-of-range values stay unverified. The range is also
  enforced by a CHECK in migration 027 (legacy: `weight_stats.py:14,28-29`).
- **Source key** = sha256 of (device, source, raw_unit, unit, unit_status, source_type, basis, ingest_source).
  Values that do and do not pass the rule therefore form **separate series** for the same device.
- **Daily selection**: per (day, source_key), the sample(s) with the latest `start_at` are picked. If they hold
  different values, the day is `ambiguous` (value and observation NULL). Otherwise the lowest id wins. All samples go
  to `weight_samples` (legacy: `weight_stats.py:34-43`).
- **Reads**: buckets show the **latest recorded day** in each week/month, not an average (legacy:
  `app/weight_stats_read.py:54-60`). Day detail returns samples (paged by observation_id, ≤100), citations (≤20) and
  the change from the previous measurement time, which is used only if that time is unambiguous and the unit is
  confirmed kg. BMI is computed only for confirmed kg plus a height effective on that day. The CDC adult category
  needs age ≥20 (legacy: `weight_stats_read.py:17-28,139-149`).
- **Muscle mass**: a manual per-day profile entry (§4), shown in the weight Day detail. It is not derived from device
  data.
- Refresh lock 72419328, cap 5000 per batch.

### 3.3 Blood pressure: METHOD `bp-same-record-v1`

- **Pairing**: systolic and diastolic must come from the **same source record**, with exactly one of each. They must
  agree on date, start, offset, device, source and ingest_source, and satisfy 0 < diastolic < systolic. Units must be
  `unverified` or `confirmed mmHg`. Basis is `source` or `operator-mmhg-v1` per component. An optional pulse is taken
  from the same record (`ecg.mean_heart_rate`, `heart_rate.resting`, `heart_rate.dynamic`) at the same instant, used
  only if exactly one exists (legacy: `app/bp_stats.py:21-71`).
- **Keys**: `source_key` = hash of (device, source, ingest, types, raw units, bases, origins). `pair_key` = hash of
  the two observation **ids**.
- **Classification**: `bp_reference.classify`, policy `aha-adult-2025-08-14-low-indicator-v1`. It needs a birth date
  and age ≥18. Severe if >180/>120, Stage 2 if ≥140/≥90, Stage 1 if ≥130/≥80, Elevated if systolic ≥120, else Normal.
  A separate `low` flag is set if <90/<60. The result is computed at read time and not stored (legacy: `app/bp_reference.py`).
- **Reads**: a series bucket shows the latest measurement time in the bucket, and is ambiguous if readings at that
  instant differ. Extent = min diastolic and max systolic. Day detail adds the current reading (latest over **all
  history**), four all-history extrema, and citations (legacy: `app/bp_stats_read.py`).
- Refresh lock 72419330, cap 5000 BP ids and 5000 paired rows.

### 3.4 Heart rate: METHOD `heart-rate-samples-v1`

- **Inputs**: `heart_rate.dynamic` from Huawei, valid and preferred, that has a wellbeing source link (legacy:
  `app/heart_rate_stats.py:54-68`).
- **Exclusions**: missing device/source, offset rejected by `_zone`, date mismatch, value ≤0, or a confirmed unit
  other than `bpm`.
- **Aggregation**: per (day, source_key=digest([METHOD, device, source, raw_unit, unit, unit_status])). Samples at the
  same instant are deduplicated (same value and offset → keep the lowest id; otherwise all are excluded). Stored:
  min, max, sum, count, excluded_count. The mean is computed at read time as sum/count, an unweighted sample mean.
  Instants go to `heart_rate_samples` (PK includes `measured_at`).
- Refresh lock 72419333, cap **50 000 rows per 31-day batch**.
- **Reads**: series resolution day|month only. Day returns ≤2000 samples joined to observations.

### 3.5 Activity: Move / Exercise / Steps, hours, workouts, workout HR

- **Day rings**: `activity_days(source_key, day, metric∈move|exercise|steps, value, partial, unavailable_reason,
  quality_flags)` with `activity_day_evidence`. Units: move kcal, exercise min, steps (legacy: `app/activity_stats_read.py:8`).
- **Goals**: the dashed goal line uses the **current** goal revision for every date (goals are not time-effective).
  Exercise has no goal. When no goal exists, hardcoded defaults are used (`goal_is_default`) (legacy:
  `activity_stats_read.py:131-140`).
- **Workouts**: shown only if `duration_ms IS NULL OR ≥120000`. Shorter workouts are counted as `hidden_workouts`.
  The breakdown gives per-activity duration share (legacy: `activity_stats_read.py:23,60-69,165-170`).
- **Hourly view**: ≤26 buckets for one day. `hourly_complete` requires all hours to be non-partial, but the
  importer always writes `partial=true`, so **`hourly_complete` is always false** (legacy: `activity_stats_read.py:31-43`,
  `activity_hours.py:185`).
- **Workout HR**: samples from `workout_heart_rate`, plus `maxHeartRate` taken from raw summaryData if it is an int
  in 1..1000.
- Read responses report `method: 'activity-v1'` hardcoded. `activity_days` has no method_version column.

### 3.6 Read endpoints (reviewer API, role `reviewer_ui`)

All endpoints are GET under `/api/stats/` unless noted. Shared limits: rate limiter (`RateLimit(maximum=120)`), non-blocking
concurrency of 4 (excess requests get 503 "busy"), 5s statement timeout, 512 KiB response cap (413). Ranges must be
1..3661 days and ≤400 buckets. Source keys are 64-hex (legacy: `app/reviewer_api.py:29-31,195-216`,
`app/sleep_stats_read.py:31-46`).

| Path | Params | Caps |
|---|---|---|
| `sleep/series` | start,end,resolution day/week/month,source,after_source | 100 sources/page, 400 buckets |
| `sleep/day` | day,source,after(-1),limit≤100,session | 100 sessions |
| `sleep/graph` | day,source | 5000 intervals, merged into compact `[ord,session,stage,ms,ms]` |
| `sleep/timing` | start,end (≤7 days),source | 100 sessions, 1000 intervals |
| `sleep/evidence` | day,source,ordinal | 20 citations |
| `weight/series`, `weight/day` | as sleep; day: after(obs id),limit≤100 | 100 samples, 20 citations |
| `weight/muscle-mass` | GET day; POST {day,mass_kg,expected_revision} | — |
| `bp/series`, `bp/day` | as sleep; day: after(pair_key),limit≤100 | 20 citations |
| `heart-rate/series`, `heart-rate/day` | resolution day/month | 2000 samples |
| `activity/series` | start,end,metric,resolution hour/day/week/month,source,after_source | hour: exactly 1 day, 26 buckets |
| `activity/day`, `activity/workout`, `activity/workout-heart-rate` | day,source,after,limit≤100; source,workout | — |
| `/api/profile`, `POST /api/profile/entries`, `/api/profile/activity-goals` (GET/POST) | before cursor; expected_revision | 100 / 50 entries per page |

### 3.7 UI views

Windows: Day, Week, Month, Year, 3 Years, 10 Years. All bounds are UTC calendar dates (legacy:
`reviewer-ui/src/stats-time.ts`).

| Metric | Day | Week/Month | Year | 3Y / 10Y | Extra fetches |
|---|---|---|---|---|---|
| Sleep | graph + day detail | day buckets | day (≈365) | week / month | 7-day timing page; on Month and Year, the previous period at **day** resolution; bucket drill-down |
| Weight | 10-year lookback at month resolution, latest point | day | day | week / month | bucket drill-down, day detail, muscle mass |
| BP | not offered | day | day | week / month | bucket drill-down, day detail |
| Heart rate | day | day | **month** | month | day samples |
| Activity | hour | day | **month** | month | month drill-down (day series), day detail, workout, workout HR |

## 4. Profile (`wellbeing_profile`)

| Entry | Table / function | Semantics |
|---|---|---|
| Birth date | `entries(kind='birth_date')` via `add_entry` | Latest revision wins. NULL clears it. Range 1900-01-01..today. |
| Height | `entries(kind='height', height_cm, effective_date)` | For a day, the entry with the greatest `effective_date ≤ day` wins (ties go to the latest revision). NULL height clears it from that date. Range 0 < h ≤ 500, ≤2 decimals. |
| Muscle mass | `muscle_mass_entries(measured_day, mass_kg)` via `add_muscle_mass` | The latest revision for that day wins. NULL clears it. |
| Activity goals | `activity_goal_entries(move_kcal 1..10000, steps 1..100000)` via `add_activity_goals` | The latest revision applies to all dates. Hardcoded defaults apply when there is no entry. |

- **Revisioning**: every table is append-only with an identity `revision`. Each writer function is a
  `SECURITY DEFINER` that takes an advisory lock, compares the caller's `expected` with the table's max revision, and
  returns `conflict` (mapped to HTTP 409) or `saved`. The expected revision is **per table**, not per
  kind, so editing height conflicts with a concurrent birth-date edit (legacy: migrations 022, 026, 031;
  `app/wellbeing_profile.py`). `recorded_by` is `operator:<UI id>`.
- **Feeds stats**: birth date gates BP classification (age ≥18) and the BMI category (age ≥20). Height drives BMI.
  Goals drive the activity goal line. Muscle mass is display only. The profile does **not** influence refresh
  output.
- **Target: home timezone and plausibility ranges** (decided). The profile gains `home_timezone`, an IANA zone
  used when a wellbeing offset is missing. It also gains optional revisioned plausibility ranges per metric (e.g. weight
  min/max kg) that flag outliers without dropping them. Neither decides units: unverified units default to the metric
  unit (§7). A change queues a refresh of the affected metric.

## 5. Performance

No EXPLAIN plans were captured. All suggestions below are **to verify with EXPLAIN (ANALYZE, BUFFERS)** against a
bootstrap-sized database.

| Read path | Year view volume | Likely cost | Suggestion |
|---|---|---|---|
| Activity series (legacy: `app/activity_stats_read.py:11-22,84-130`) | ≈365 day rows × metric, plus workouts. The `ELIGIBLE_DAYS` CTE is evaluated in 3-4 separate statements (sources/UNION, summary, buckets, breakdown) | A correlated `EXISTS` per day row joins `activity_day_evidence → source_records → source_files`. 10 Years ≈ 3650 rows × several passes. In the hour path the CTE has no day filter (`:105-115`) and relies on predicate push-down | Drop the read-time domain EXISTS (insert triggers already enforce a wellbeing domain), or materialize an `eligible` flag; use a single statement for summary+buckets |
| Sleep series (legacy: `app/sleep_stats_read.py:57-82`) | 365 rows; Year **also** fetches the previous year at day resolution (`reviewer-ui/src/SleepChart.tsx:146-154`) | Cheap per query, but the UI issues series + prior + timing + drill-down in parallel | Concurrency cap of 4 with non-blocking acquire (legacy: `app/reviewer_api.py:30,198`) turns parallel bursts into 503s that look like slow or failed graphs; queue instead |
| Weight series (legacy: `app/weight_stats_read.py:39-62`) | Day window fetches **10 years** at month resolution | Two scans of `weight_days`; the GROUP BY over 9 columns for sources | Use a source table instead of GROUP BY |
| BP series/day (legacy: `app/bp_stats_read.py:53-81,110-136`) | Year: CTE `SELECT *` plus self-join, plus an extent query; day: 6 all-history queries | Extrema and latest are over all history (indexes `bp_*_history`, `bp_source_time` exist) | Fold the extrema into one query; check index use |
| HR day (legacy: `app/heart_rate_stats_read.py:57-64`) | ≤2001 samples, each joined to `health.observations` by id | Up to 2000 PK lookups into the largest table | Store value in `heart_rate_samples` |
| HR series | Year = month buckets over ≈365 rows | Cheap | — |
| `wellbeing_summary` tool (legacy: `app/medical_tools.py:66-74`) | Whole history if no dates are given | Joins every sample to its source links/records/files; `count(DISTINCT sf.id)`; full scan for HR | Bound the date range; precompute |
| `wellbeing_coverage` (legacy: `medical_tools.py:50-52`) | All wellbeing observations | Full GROUP BY with no SQL LIMIT (truncated in Python) | Cache or materialize |
| Refresh bounds (legacy: `app/stats_refresh.py:12-17`) | min/max/count over the full metric history | Under a 5s timeout; risk for HR | Use the index `wellbeing_metric_date` |

## 6. Known issues and target changes

Status: **D** = decided, **P** = proposed. All items were verified in code unless marked otherwise.

| # | Issue | Evidence (legacy) | Target |
|---|---|---|---|
| 1 | Wellbeing comes from a bootstrap bundle; new Huawei import is deferred | — | D |
| 2 | Hardcoded weight unit range in code and CHECK | `app/weight_stats.py:28`, migration 027 | D: default unit kg plus optional plausibility range, see §7 (was: profile `weight_unit_rule` (§4) |
| 3 | Imports and refreshes run as `migrator` (schema owner); only the Huawei import uses `importer` | `activity.py:331`, `*_stats.py` refresh, `huawei.py:303` | D: dedicated wellbeing writer role with INSERT/DELETE on `wellbeing_stats` only |
| 4 | Refresh skeleton duplicated four times (range check, timeout, lock, cap, delete, insert); sleep has its own `refresh_all` | `sleep_stats.py:158-267`, `weight_stats.py:46-97`, `bp_stats.py:74-133`, `heart_rate_stats.py:47-98` | P: one refresh framework with per-metric `select/summarize/write` |
| 5 | Three key-hashing variants: `common.digest` (sorted canonical JSON, METHOD-prefixed: activity, HR); local `json.dumps` without sort_keys or METHOD (sleep, weight, BP); BP `pair_key` from **database ids** (not stable across rebuilds) | `app/common.py:16-21`, `sleep_stats.py:30-31`, `bp_stats.py:17-18,67` | P: unify, but only together with a METHOD bump; source keys appear in UI URLs |
| 6 | Two offset parsers (±23:59 vs ±14:00) | §2.6 | P: one parser, ±14:00, shared by all |
| 7 | Allowlist contains a category named after one specific export | `huawei.py:23`, `create_huawei_bundle.py:15` | P: pattern match on the export root, or drop it |
| 8 | Activity, hours and the Huawei import share `ingest_source='huawei_health_export'`; `validate-huawei` and a Huawei re-import compare **all** such rows with the bundle counts, so they fail after an activity import | `activity.py:105`, `huawei.py:454-461,440-442` | P: new ingest_source values (new migration) or a count filter on path prefix |
| 9 | Missing device/source/type stored as the literal `'unknown'` | `activity.py:132-134` | P: NULL + quality flag |
| 10 | Sport intervals that cross local midnight invalidate the whole source-day | `activity_hours.py:89,203` | P: split per minute by local day |
| 11 | `hourly_complete` can never be true (hours always partial) | `activity_hours.py:185`, `activity_stats_read.py:41` | P: define a completion rule or drop the flag |
| 12 | Near-limit caps raise and abort the batch: sleep 5000 stages per 5-day window, HR 50 000/31 days, weight/BP 5000; display caps: HR day 2000, sleep graph 5000, workout HR 5000 | files in §3 | P: adaptive batch size; report truncation instead of failing (actual data volumes unverified) |
| 13 | Advisory lock 72419330 shared by BP refresh and `add_activity_goals` | `bp_stats.py:80`, migration 031:129 | P: distinct lock ids in a registry |
| 14 | BP `BANDS` boundaries (Severe starts at 180/120) disagree with `classify` (>180/>120) | `bp_reference.py:6-11,20` | P: single source of truth |
| 15 | `wellbeing_summary` joins through `observation_sources`, so an observation with several source links is counted multiple times in `sample_count`, min/max/avg | `medical_tools.py:70` | P: aggregate observations first |
| 16 | Activity has no refresh and no `method_version` on days; the response METHOD is hardcoded `activity-v1`; the `activity_hours` default `activity-v1` ≠ the code METHOD | `activity_stats_read.py:135`, migration 033 | P: method column, rebuild from source records |
| 17 | Single-import guards (`*_imports` one row) block any second export without "reconciliation", which is unimplemented | `activity.py:333-337`, `activity_hours.py:249-253`, `workout_heart_rate.py:130-134` | Deferred with new imports |
| 18 | Activity goals are not time-effective; defaults are hardcoded in two places | `wellbeing_profile.py:131-132`, `activity_stats_read.py:139` | P: `effective_date` on goals; defaults in one config |
| 19 | Weight in-range and out-of-range values split into separate series | `weight_stats.py:30-32` | Kept by the D rule (basis is part of the key) |
| 20 | Refresh `--all` commits batch by batch; readers can see a mix of states mid-run; METHOD bumps leave old rows behind | `stats_refresh.py:27-42` | P: cleanup command for retired METHOD rows |
| 21 | Profile conflict scope is the whole table, not the entry kind | migration 022 | P: acceptable; document |
| 22 | `activity_workouts.activity` CHECK allows `other`, which is never produced | migration 031, `activity.py:305` | P: remove or map |

## 7. Target: Pragmatic Defaults (decided)

Wellbeing data favours usability over clinical strictness. Rules:

- Raw values, raw units, offsets, quality flags and provenance are always **stored as received**.
- Derived tables and views apply the defaults below **instead of discarding data**.
- Every row that relies on a default carries a marker (`basis`/flag), so the UI and agent can tell it apart from source-confirmed values.
- Clinical evidence is not affected.

| Area | Legacy behaviour | Target default |
|---|---|---|
| Units | Unverified units excluded or need an operator rule (weight range rule; unconditional mmHg for BP) | Unverified units are assumed to be the metric's canonical metric unit: kg, mmHg, bpm, kcal, m. Marked `unit_basis='default'`. No imperial support. |
| Plausibility | Hard-coded weight range decides the unit | Optional per-subject plausibility ranges in the profile, for example a weight range. Values outside the range are flagged `outlier` and shown, not dropped. Default: none. |
| Missing or invalid offset | Row excluded from stats | The subject's home timezone from the profile is used. Marked `offset_assumed`. |
| Offset parsing | Two parsers with different ranges | One parser accepting the ISO range ±14:00. Anything else is treated as missing, which falls back to the home timezone. |
| Overlapping sleep sessions | All overlapping sessions discarded | Keep the session with the most asleep time and drop the duplicates it overlaps. Flag `overlap_resolved`. |
| Overlapping stages | All discarded | Later-recorded stage wins on the overlap. Flag. |
| Weight: different values at the same latest instant | Day marked ambiguous, no value | Take the mean of the tied values. Flag `tie_averaged`; samples are still listed. |
| Activity interval crossing local midnight | The whole day is dropped | Split at midnight, proportionally to duration |
| `partial` / completeness flags | Several rules can make a day permanently partial (e.g. `hourly_complete` can never be true) | Flags are informational. They are shown as a hint and never hide data. |
| Refresh caps | A refresh that exceeds its cap raises and fails | Process in smaller batches. Never fail because of volume. |
| Re-import | A second, different bundle is refused ("reconciliation required") | Re-import replaces overlapping data by source and time range (upsert). Provenance records which import supplied each row. |
| Validation | Exact count equality with the bundle, otherwise failure | Summary report with counts and warnings. Only structural errors fail. |
| Method versions | Old method rows accumulate | A refresh replaces all rows for its range regardless of method |

These rules supersede the stricter legacy rules described in §2–§3, and the weight unit
rule in [data-model.md](data-model.md) §6. The profile range becomes an optional plausibility
check, not a unit rule.
