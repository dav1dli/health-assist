# Wellbeing domain

Scope: device wellbeing data (sleep, weight, blood pressure, heart rate, activity), kept
apart from clinical evidence. Covers the existing data and its provenance, the derivation
rule for each metric, the derived `wellbeing_stats` tables and their refresh, the read API
and UI views, the profile inputs, read-path performance, and the target defaults (§7).
Data comes from the private bundle. Import of new exports is deferred.

## 1. Domain overview and separation from clinical evidence

| Mechanism | Behavior | Legacy |
|---|---|---|
| `evidence_domain` column | `health.source_files`, `health.observations` and `health.quality_issues` carry `evidence_domain IN ('clinical','wellbeing')` and `ingest_source IN ('reviewed_medical','huawei_health_export')`. Defaults are clinical/reviewed. | `database/migrations/010_huawei_source_ingestion.sql` |
| Clinical-only view | `health.exact_observations` filters `evidence_domain='clinical'`, so clinical summary tools cannot see wellbeing rows. | migration 010, 012 |
| Separate agent tools | `wellbeing_coverage`, `wellbeing_history` and `wellbeing_summary` (MCP and `/v1/wellbeing/*`) read only `evidence_domain='wellbeing'`. Clinical `coverage`/`history` filter `'clinical'`. Tool text says that wellbeing samples are not clinical measurements. | `app/medical_tools.py:27-74`, `app/mcp_service.py:46,78-94`, `app/api.py:243-256` |
| Derived data in its own schemas | `wellbeing_stats.*` holds derived summaries and `wellbeing_profile.*` holds user-entered profile data. Insert triggers reject evidence links that point at non-wellbeing rows. | migrations 021-034 |
| Agent visibility | Hermes tools read raw wellbeing observations only. No tool exposes `wellbeing_stats` or `wellbeing_profile`. Only the reviewer UI API reads them. | grep: only `app/*_stats*.py`, `reviewer_api.py` |
| No clinical equivalence | A wellbeing BP or weight value is never merged with a clinical value. BP and BMI categories are labelled "not a diagnosis". | `app/bp_reference.py:1`, `app/weight_stats_read.py:14` |

Legacy: every row uses `subject_key='local'`. Target: rows belong to a subject (data-model.md §8).

## 2. Existing data and its provenance

The new app starts from the existing PostgreSQL data, carried in the private bundle.
Import of new device exports is deferred and will be designed fresh. The legacy file
importers are not carried over. The data already present has this shape:

| Data | Where it lives | Provenance kept |
|---|---|---|
| Sleep sessions and stages, weight, blood pressure, heart rate (samples) | `health.observations` with `evidence_domain='wellbeing'`, linked through `observation_sources` to `health.source_records` and `health.source_files` (paths `huawei/...`) | File hash and size; record hash, native id, version, type/device/source codes, raw payload (JSONB), raw epoch milliseconds; raw unit, unit status, quality status, `is_preferred` and source flags exactly as received |
| Activity rings (move, exercise, steps), hourly activity, workouts, workout heart-rate tracks | Directly in `wellbeing_stats.activity_*` and `workout_heart_rate`, with evidence links to `health.source_records` (paths `huawei/activity-v1/...`) | Same record-level provenance; `raw_values` per workout; quality flags |

Activity data is primary: it is not derivable from observations and must always be
carried in the bundle. Sleep, weight, BP and heart-rate stats are derived and can be
rebuilt by a refresh.

Observation vocabulary used by the derivations: `body_weight`, `sleep.session`,
`sleep.stage`, `blood_pressure.systolic`/`.diastolic`, `heart_rate.dynamic`/`.resting`,
`ecg.mean_heart_rate`.

**Time.** Instants are stored in UTC, together with the device's fixed UTC offset string
(`±HHMM`) in `timezone_name`. Local dates are derived from that offset. Target: one
offset parser accepting ±14:00. A missing or invalid offset falls back to the subject's
home timezone (§7).

## 3. Metrics

Sections 3.1–3.6 describe the **legacy** rules and endpoints; the implemented target (methods `sleep-v6`,
`weight-v5`, `bp-v2`, `heart-rate-v2`, `spo2-v1`, the refresh framework and the `/api/wellbeing` reads) is in §9.

Legacy common refresh pattern for sleep, weight, BP and HR. Each refresh is an explicit CLI call:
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
- **Target: common profile, home timezone** (decided). The profile moves to a shared `profile` schema, one per
  subject, used by both clinical and wellbeing views. It gains `home_timezone`, an IANA zone used when a wellbeing
  offset is missing (§7). Changing it queues a wellbeing refresh.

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
| 1 | Wellbeing data comes from the bundle; import of new exports is deferred and designed fresh | — | D |
| 2 | Hardcoded weight unit range in code and CHECK | `app/weight_stats.py:28`, migration 027 | D: body weight is always kg, see §7 |
| 3 | Imports and refreshes run as `migrator` (schema owner); only the Huawei import uses `importer` | `activity.py:331`, `*_stats.py` refresh, `huawei.py:303` | D: dedicated wellbeing writer role with INSERT/DELETE on `wellbeing_stats` only |
| 4 | Refresh skeleton duplicated four times (range check, timeout, lock, cap, delete, insert); sleep has its own `refresh_all` | `sleep_stats.py:158-267`, `weight_stats.py:46-97`, `bp_stats.py:74-133`, `heart_rate_stats.py:47-98` | D: done, `wellbeing/refresh.py` (§9.1) |
| 5 | Three key-hashing variants: `common.digest` (sorted canonical JSON, METHOD-prefixed: activity, HR); local `json.dumps` without sort_keys or METHOD (sleep, weight, BP); BP `pair_key` from **database ids** (not stable across rebuilds) | `app/common.py:16-21`, `sleep_stats.py:30-31`, `bp_stats.py:17-18,67` | D: done with the METHOD bump; one key function without the method (§9.1) |
| 6 | Two offset parsers (±23:59 vs ±14:00) | legacy parsers in `huawei.py:142`, `activity.py:34` | D: one parser, ±14:00, home-timezone fallback (§7) |
| 9 | Missing device/source/type stored as the literal `'unknown'` | `activity.py:132-134` | P: NULL + quality flag |
| 11 | `hourly_complete` can never be true (hours always partial) | `activity_hours.py:185`, `activity_stats_read.py:41` | D: rule defined (§9.3) |
| 12 | Near-limit caps raise and abort the batch: sleep 5000 stages per 5-day window, HR 50 000/31 days, weight/BP 5000; display caps: HR day 2000, sleep graph 5000, workout HR 5000 | files in §3 | D: refresh batches adapt to volume (§9.1); display caps report `truncated` |
| 13 | Advisory lock 72419330 shared by BP refresh and `add_activity_goals` | `bp_stats.py:80`, migration 031:129 | D: `ops.lock_ids` registry (baseline) |
| 14 | BP `BANDS` boundaries (Severe starts at 180/120) disagree with `classify` (>180/>120) | `bp_reference.py:6-11,20` | D: one threshold table; exactly 180/120 is Stage 2 (§9.2) |
| 15 | `wellbeing_summary` joins through `observation_sources`, so an observation with several source links is counted multiple times in `sample_count`, min/max/avg | `medical_tools.py:70` | P: aggregate observations first |
| 16 | Activity has no refresh and no `method_version` on days; the response METHOD is hardcoded `activity-v1`; the `activity_hours` default `activity-v1` ≠ the code METHOD | `activity_stats_read.py:135`, migration 033 | P: method column, rebuild from source records |
| 18 | Activity goals are not time-effective; defaults are hardcoded in two places | `wellbeing_profile.py:131-132`, `activity_stats_read.py:139` | P: `effective_date` on goals; defaults in one config |
| 19 | Weight values that pass and fail the unit range split into separate series | `weight_stats.py:30-32` | D: resolved; body weight is always kg (§7) |
| 20 | Refresh `--all` commits batch by batch; readers can see a mix of states mid-run; METHOD bumps leave old rows behind | `stats_refresh.py:27-42` | D: a refresh replaces rows of every method in its range; the full-history refresh covers existing derived rows (§9.1) |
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
| Units | Unverified units excluded or need an operator rule (weight range rule; unconditional mmHg for BP) | Body weight is always kg. Other unverified units are assumed to be the metric's canonical metric unit: mmHg, bpm, kcal, m. Marked `unit_basis='default'`. No imperial support. |
| Missing or invalid offset | Row excluded from stats | The subject's home timezone from the profile is used. Marked `offset_assumed`. |
| Offset parsing | Two parsers with different ranges | One parser accepting the ISO range ±14:00. Anything else is treated as missing, which falls back to the home timezone. |
| Overlapping sleep sessions | All overlapping sessions discarded | Keep the session with the most asleep time and drop the duplicates it overlaps. Flag `overlap_resolved`. |
| Overlapping stages | All discarded | Later-recorded stage wins on the overlap. Flag. |
| Weight: different values at the same latest instant | Day marked ambiguous, no value | Take the mean of the tied values. Flag `tie_averaged`; samples are still listed. |
| Activity interval crossing local midnight | The whole day is dropped | Split at midnight, proportionally to duration |
| `partial` / completeness flags | Several rules can make a day permanently partial (e.g. `hourly_complete` can never be true) | Flags are informational. They are shown as a hint and never hide data. |
| Refresh caps | A refresh that exceeds its cap raises and fails | Process in smaller batches. Never fail because of volume. |
| Re-import (future importer) | A second, different bundle is refused ("reconciliation required") | Re-import replaces overlapping data by source and time range (upsert). Provenance records which import supplied each row. |
| Validation | Exact count equality with the bundle, otherwise failure | Summary report with counts and warnings. Only structural errors fail. |
| Method versions | Old method rows accumulate | A refresh replaces all rows for its range regardless of method |

These rules supersede the stricter legacy rules described in §3, and the weight unit
rule in [data-model.md](data-model.md) §6. Optional plausibility ranges are in the backlog.

## 8. Target: Body Composition and Other Body Measurements (decided)

The profile holds attributes of the person: display name, birth date, height (dated),
home timezone and activity goals. Body composition is **measured over time**, so it is
not part of the profile.

| Measurement | Model | Source |
|---|---|---|
| Body weight | Wellbeing observation `body_weight`, kg | Device imports; manual entry |
| Body fat %, muscle mass (kg), body water % | Wellbeing observations (`body_composition.fat_percentage`, `body_composition.muscle_mass`, `body_composition.total_body_water_percentage`) | Future scale imports; manual entry |
| BMI | **Computed at read time** from the weight of the day and the height in effect that day. Never stored as a measurement. | — |
| Clinical body scans | Remain clinical observations (`body_composition.*` in the clinical domain). The Body charts may show them as separately marked clinical points. They are never merged into device series. | Reviewed documents |
| Oxygen saturation (SpO₂) | Wellbeing observation `oxygen_saturation`, %. Shown under Body with day/period views like heart rate. | Device imports |

**Manual entry.** A user or admin can add a body measurement for a day. It is stored as a
wellbeing observation with `origin='manual'`, a provenance source record `manual entry`
naming the actor, and the entry time. It goes through a `SECURITY DEFINER` function. A
manual entry is corrected by a newer entry (latest wins), never edited in place.

The legacy per-day muscle-mass profile entry is removed. It held no data.

## 9. Implementation (Wellbeing slice, decided)

Code: `src/backend/health_assist/wellbeing/`; schema `src/db/schema/004_wellbeing.sql` (sleep timing and coverage: `006_sleep_coverage.sql`); web
decisions in [web-app.md](web-app.md) §8 Wellbeing.

### 9.1 Refresh framework

| Topic | Rule |
|---|---|
| Entry points | `refresh_wellbeing` job and `health-assist stats refresh` → `wellbeing.refresh.refresh(conn, subject, metric, start, end)` as `health_stats_writer`. `metric` = `all` or `sleep`, `weight`, `blood_pressure`, `heart_rate`, `spo2`; range inclusive or omitted (full history = bounds of the input observations and of the existing derived rows). Activity is primary and not refreshed. |
| Methods | `sleep-v6` (§10), `weight-v5`, `bp-v2`, `heart-rate-v2` (dynamic and resting), `spo2-v1`. |
| Batches | Per metric: session advisory lock (`sleep_refresh`, `weight_refresh`, `bp_refresh`, `heart_rate_refresh`, `spo2_refresh`); 31-day batches that halve while the input count exceeds the metric's soft cap (sleep/weight/BP 20 000, heart rate/SpO₂ 60 000) and double (≤366) after small batches; a one-day batch is always processed. Inputs are read with a margin (sleep 2 days, others 1) and only days inside the batch are written. Never fails on volume. |
| Replace | One transaction per batch: delete every derived row of the batch's days **whatever its method_version** (children cascade), insert the new rows. Re-running gives the same rows. |
| Inputs | Preferred, valid wellbeing observations of the metric with an instant in the window, or (day precision) a collection date in it; any ingest source, including `manual_entry`. |
| Offsets | One parser (`common.parse_offset`): `±HH:MM`, `±HHMM`, `±HH`, `Z`/`UTC`, within ±14:00. Missing or invalid → the subject's home time zone at that instant (`offset_assumed` on the row and/or flag). |
| Keys | `source_key` = sha256 of the canonical JSON (sorted keys, compact) of `{metric, ingest_source, device_code, source_code[, raw_unit]}`; the method is not part of it, so keys survive method bumps. BP `pair_key` = sha256 of `{record hash, systolic semantic key, diastolic semantic key}` (stable across rebuilds). |
| Units | Confirmed canonical unit → `unit_basis='source'`; unverified → `default` (canonical unit assumed: kg, mmHg, bpm, %); a confirmed other unit is excluded (no conversion). |
| Exclusions | Not silently dropped: the report counts them by reason (`missing_device_or_source`, `unit_not_kg`, `invalid_value`, `no_instant`, `duplicate_instant`, `unpaired_or_invalid`, `session_over_24h`, …). |
| Flags | `partial` (activity; sleep before `sleep-v6`), `overlap_resolved`, `tie_averaged`, `tie_resolved` (new in 004), `offset_assumed`, `low_coverage` and `inputs_discarded` (sleep, new in 006); informational only. |

### 9.2 Per-metric rules (target)

| Metric | Rule |
|---|---|
| Sleep | As §3.1 with: series per (ingest, device, source); overlapping sessions → keep the one with most contained asleep time (ties: longer, then earlier), drop those it overlaps (`conflict_count`, `overlap_resolved`); overlapping stages → the later-recorded stage (higher observation id) wins the overlap, the earlier is cut; Dream stays `dream` (not REM) and counts as asleep; naps are never asleep; `awakening_count` always computed; unknown and nap time are recorded as `unknown_ms`/`nap_ms` (they count as stage coverage). Main session, onset, final wake, `stage_coverage` and the flags `low_coverage`/`inputs_discarded` (which replace `partial` since `sleep-v6`): §10. `sleep-v5` set `partial` when inputs were discarded or more than 15 minutes of the main session were not covered by stages. |
| Weight | Always kg; per day and series the latest sample (instant; day-precision manual entries use their entry time); different values at the latest instant → their mean (`tie_averaged`, no single observation); manual entries form their own series (`manual_entry`, device `manual`). |
| Blood pressure | Same-record pairing as §3.3; unverified units → mmHg default; categories at read time from one threshold table: Severe >180 or >120, Stage 2 ≥140/≥90, Stage 1 ≥130/≥80, Elevated systolic ≥120, else Normal; separate low indicator <90/<60; adults ≥18 with a birth date. Policy `aha-adult-2025-08-14-low-indicator-v2`. |
| Heart rate | Dynamic samples: one per instant (equal values collapse; different values → later-recorded wins, `tie_resolved`); day min/max/sum/count, mean = sum/count. Resting (`heart_rate.resting`): latest value per day and series → `resting_heart_rate_days`. |
| SpO₂ | `oxygen_saturation`, %, values in (0, 100], same sample rules as heart rate → `spo2_days`, `spo2_samples`. |
| Body measurements | Manual entry (§8) through `wellbeing.add_body_measurement()`: observation origin `manual`, ingest `manual_entry`, source file `manual/<uuid>` and record `manual entry` with `entered_by`/`entered_at`; ≤2 decimals, kg in (0, 1000], % in (0, 100]. Reads: latest value per day and source (newest entry wins). |
| Activity | Read as stored. Interval values crossing local midnight are split proportionally (`common.split_at_midnight`, for the importer). |

### 9.3 Reads

| Topic | Rule |
|---|---|
| Auto source | Without a requested source and with several sources, per day the source with the most data that day: sleep most recorded stage time, weight/heart rate/SpO₂ most samples, BP most readings, activity a value present then the largest value, body measurements most entries; ties lowest key. Each bucket carries `source_key` (the source of most of its days) and `mixed_sources`. An explicit `source` still selects one series. |
| `hourly_complete` | True when the day's hourly buckets are contiguous from local 00:00 to the next local 00:00 and not truncated; `partial` hour flags do not matter. `hourly_total` and `day_total` are shown side by side. |
| Goals | From the profile (defaults when unset), for move and steps; exercise has none. |
| Activity domain check | Dropped at read time (insert triggers guarantee wellbeing evidence). |

## 10. Sleep Day Timing and Stage Coverage (decided)

**Sleep interval.** The night's day view shows when sleep started and ended, not only its
length, on the night's local clock (recorded offset, or the home time zone when assumed):

| Value | Definition |
|---|---|
| In bed | Start and end of the main recorded session (as before) |
| Fell asleep | Start of the first asleep stage (deep, light, dream) of the main session |
| Woke up | End of the last asleep stage of the main session (final awakening; later awake time is excluded) |
| Asleep span | Woke up minus fell asleep; shown next to the asleep total, which excludes awake periods inside the span |

The values are computed at refresh and stored on the night (`sleep_onset_at`,
`final_wake_at`), so the week/month tables and the agent can use them without reading stages.

**Stage coverage replaces `partial`.** The binary `partial` flag was set on about half of real
nights and said nothing about how much was missing. Each night now carries
`stage_coverage` = time of the main session covered by any stage ÷ main session length,
0–100 %, shown on the day view and in tables. Flags:

| Flag | When |
|---|---|
| `low_coverage` | `stage_coverage` below 80 % |
| `inputs_discarded` | inputs of that night were discarded (overlap, invalid stage, stage outside its session) |

Bars and rows are faded only for these flags, with the reason on hover/focus. The method
becomes `sleep-v6`; a refresh rebuilds every night.

**Implementation (`sleep-v6`, migration `006_sleep_coverage`).**

| Topic | Rule |
|---|---|
| Main session | Most asleep time (deep + light + dream), then the longer session, then the lower ordinal. Computed at refresh and stored as `sleep_days.main_session`; the API returns it as `main_session` and the UI draws it (it no longer chooses one itself). |
| Stored on the night | `sleep_onset_at`, `final_wake_at` (NULL without an asleep stage in the main session), `stage_coverage`, `main_session` and `utc_offset_minutes` (the main session's offset, i.e. the night's clock; `offset_assumed` marks the home-time-zone fallback). Awake periods inside the span count towards the asleep span but not the asleep total; awake, nap-label and unknown time after the last asleep stage are excluded; other sessions (naps) never move the onset or final wake. |
| `stage_coverage` | Stage-covered time of the main session ÷ its length × 100, **truncated** to one decimal (`NUMERIC(4,1)`), so 100.0 only when fully covered and a value below 80.0 exactly when the ratio is below 80 %. Exactly 80.0 is not low. Any stage label (including unknown and nap) counts as covered. |
| Flags | `low_coverage` ⇔ `stage_coverage` < 80; `inputs_discarded` when a session was dropped or a stage cut by an overlap, a stage with an invalid interval starts inside a kept session, or a stage overlaps a kept session without being contained (night-level, as before). `overlap_resolved` and `offset_assumed` stay. A CHECK forbids `partial` on rows with `stage_coverage` and ties `low_coverage` to the value; `partial` stays in the vocabulary for activity rows and un-refreshed older sleep rows. |
| Reads | Day graph summary, series buckets, view and overview carry `sleep_onset_at`/`final_wake_at` as ISO instants with the night's offset (e.g. `2024-01-09T22:30:00+01:00`), `sleep_onset_local`/`final_wake_local` (`HH:MM` on that clock), `asleep_span_ms`, `stage_coverage` and `flag_reasons` (`{flag: reason}`, the low-coverage reason names the value). The day summary adds `in_bed_{start,end}_{at,local}` (main session bounds). Buckets: onset and final wake only for a bucket of one night; always `mean_asleep_span_ms`, `mean_stage_coverage`, `min_stage_coverage`, `low_coverage_days`, `inputs_discarded_days`; `partial` is no longer a bucket field. The agent API has no sleep tool and is unchanged. |
