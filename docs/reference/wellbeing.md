# Wellbeing domain

Reference for device wellbeing data: sleep, weight and body composition, blood pressure,
heart rate, SpO₂ and activity. Covers where the data comes from, the shared rules and
pragmatic defaults, the derivation of each metric, the profile, the stats refresh, the
read API and the chart views. Screens are described in [web-app.md](web-app.md). Table
layouts are in [data-model.md](data-model.md).

Code: `src/backend/health_assist/wellbeing/`, `src/backend/health_assist/profile.py`,
`src/backend/health_assist/web/routers/wellbeing.py` and `profile.py`. Schema:
`src/db/schema/001_baseline.sql` (sections 6 and 7), `003_profile_without_muscle_mass.sql`,
`004_wellbeing.sql`, `006_sleep_coverage.sql`, `015_device_sync_import.sql`; the Apple Health
import is in `src/backend/health_assist/device_sync/` (`importer.py`, `activity.py`).

## 1. Separation from clinical evidence

| Mechanism | Rule |
|---|---|
| `evidence_domain` | `health.source_files`, `health.observations` and `health.quality_issues` carry `evidence_domain IN ('clinical','wellbeing')`. Wellbeing rows use `ingest_source` `huawei_health_export` (device export data), `apple_health_sync` (Apple Health through PulsHealth, §2.4) or `manual_entry` (manual body measurements). |
| Clinical-only view | `health.exact_observations` keeps only `evidence_domain='clinical'`, so clinical summaries never see device values. |
| Derived schemas | Derived stats and primary activity data live in schema `wellbeing`; the profile lives in schema `profile`. Insert triggers on derived tables (`wellbeing.validate_*`) reject evidence links to non-wellbeing observations or records. |
| No clinical equivalence | A wellbeing value is never merged into a clinical series. BP and BMI categories are labelled as orientation, "not a diagnosis" (`wellbeing/reference.py`). |
| Agent tools | `wellbeing_coverage`, `wellbeing_history`, `wellbeing_summary` read wellbeing observations only (`wellbeing_evidence.py`), never derived tables. There is no sleep tool. The local date, also for `start`/`end`, is the collection date, else (synced samples) the day of the instant in the home time zone, marked `local_date_assumed`. See [agent-api.md](../components/agent-api.md). |

## 2. Data sources and provenance

### 2.1 Sources

| Source | How it arrives | Stored as |
|---|---|---|
| Device export data (sleep sessions and stages, weight, BP, heart rate, SpO₂) | Loaded with a data bundle ([bundle.md](bundle.md)) | `health.observations` with `evidence_domain='wellbeing'`, linked through `health.observation_sources` to `health.source_records` and `health.source_files` |
| Activity (rings, hours, workouts, workout heart rate) | Loaded with a data bundle | `wellbeing.activity_*` and `wellbeing.workout_heart_rate`, with evidence links to `health.source_records` |
| Manual body measurements | Web app or API (§4.7) | Wellbeing observation with `origin='manual'`, `ingest_source='manual_entry'` |
| Apple Health (Huawei Health, scale apps, the iPhone) | PulsHealth uploads, imported by the worker (§2.4) | Observations with `ingest_source='apple_health_sync'`; activity in `wellbeing.activity_*` (method `apple-health-sync-v1`) |

Importing new device exports is not implemented; export data arrives through bundles.

Provenance is kept as received: file hash and size; record hash, native key, type, device
and source codes, raw payload; raw value, raw unit, unit status, quality status,
`is_preferred`, the recorded offset string (`timezone_name`) and the UTC instants.

### 2.2 Observation vocabulary

| Metric | Used by |
|---|---|
| `sleep.session` (value text `recorded_sleep_session`), `sleep.stage` (unit `interval`) | Sleep |
| `body_weight` | Weight |
| `body_composition.fat_percentage`, `body_composition.waist_circumference` | Body composition. `muscle_mass` and `total_body_water_percentage` are accepted by the schema but not shown or offered: neither Apple Health nor the Huawei data has them |
| `blood_pressure.systolic`, `blood_pressure.diastolic` | Blood pressure |
| `ecg.mean_heart_rate`, `heart_rate.resting`, `heart_rate.dynamic` | BP pulse; heart rate |
| `oxygen_saturation` | SpO₂ |
| `activity.steps` (count), `activity.move` (kcal, active energy), `activity.exercise` (min) | Apple Health activity samples, summed into the activity series (§4.8); not read directly |
| `activity.workout` (value text: the type) | Synced workouts, source of `activity_workouts` (§4.8) |

### 2.3 Derived and primary tables

| Kind | Tables | Rule |
|---|---|---|
| Derived | `sleep_days`, `sleep_sessions`, `sleep_intervals`, `sleep_session_observations`, `sleep_interval_observations`, `weight_days`, `weight_samples`, `bp_measurements`, `heart_rate_days`, `resting_heart_rate_days`, `spo2_days` | Rebuilt by the stats refresh (§6). Never carried in bundles; refresh after a bundle load. `method_version` is part of every primary key. |
| Primary | `activity_sources`, `activity_days`, `activity_day_evidence`, `activity_hours`, `activity_hour_evidence`, `activity_workouts`, `activity_workout_evidence`, `workout_heart_rate`, `activity_imports`, `activity_hour_imports`, `workout_heart_rate_imports` | Carried in bundles. Cannot be recomputed from observations. Never refreshed. |

### 2.4 Apple Health sync import

Stored PulsHealth batches ([../components/device-ingest.md](../components/device-ingest.md)) are
imported by the job worker whenever no job is queued, oldest first, or at once with
`device-sync import` ([cli.md](../cli.md)). Code: `device_sync/importer.py`; migration 015.

| Rule | Detail |
|---|---|
| Provenance | One source file per batch (`device-sync/<connection>/<batch id>`, kind `PulsHealth batch`, the batch's hash and size). One source record per sample: record key = Apple Health UUID, `native_id` = `HKMetadataKeySyncIdentifier`, `record_version` = `HKMetadataKeySyncVersion`, `source_code` = the writing app's bundle id, `device_code` = `Apple Health` or `Apple Health/<model>` (never the device's name), payload = the sample without the fields kept in columns |
| Observations | Heart rate → `heart_rate.dynamic`, resting heart rate → `heart_rate.resting`, SpO₂ → `oxygen_saturation`, body mass → `body_weight`, body fat → `body_composition.fat_percentage`, waist → `body_composition.waist_circumference`, BP → `blood_pressure.systolic`/`diastolic`, steps, active energy and exercise time → `activity.*`; sleep: in bed → `sleep.session`, stages → `sleep.stage` with the HealthKit value name. Workout → `activity.workout` (value text = its type). Other types (lean body mass) are kept as records only. Origin `device`, quality `valid` |
| Units | A known raw unit (`count/min`, `kg`, `%`, `kcal`, `count`, `min`, `cm`, `mmHg`) becomes the canonical unit, confirmed; no unit → canonical, unverified; any other unit is kept as reported and the derivation excludes it. A `%` value ≤ 1 (HealthKit fractions) is multiplied by 100 and flagged `converted: fraction_to_percent` |
| Time | UTC instants; no offset is stored because PulsHealth reports the phone's zone at sync time, so derived rows use the home time zone (`offset_assumed`) |
| One measurement | The same Apple Health UUID is stored once per subject (semantic key), however often it is sent. Apple Health replaces a measurement by writing a new UUID with a higher sync version: per (source app, sample type, sync identifier) only the highest version stays preferred (a scale app may give the weight, body fat and BMI samples of one weigh-in the same identifier), the others get `is_preferred = false` and flag `superseded` |
| Deletions | A deleted UUID's observation gets `is_preferred = false` and flag `deleted_in_source`; nothing is removed |
| Rebuild | The import marks the changed days (±1) in `device_sync.rebuild_days`, in the same transaction: days of new, replaced and deleted observations. Then the marked days are refreshed: sleep, weight, heart rate, SpO₂, blood pressure (§6) and the Apple Health activity series (§4.8). Days more than a week apart are separate ranges, so one old sample does not rebuild the years in between. A mark is removed only after its day is rebuilt: an interrupted or failed rebuild is continued by the next run |
| Failures | A batch that cannot be read (`invalid_batch`) or whose data the database refuses (`rejected_by_database`) is recorded as failed and skipped; `device-sync import --retry-failed` tries those again. Any other error, such as a statement timeout, leaves the batch waiting and pauses the worker's import for 10 minutes; a metric that cannot be rebuilt does not hold up the others |
| Characters | NUL and unpaired surrogates, which PostgreSQL cannot store, become U+FFFD in the record; the stored batch keeps the original |

Sources are never pooled: Huawei export data, each Apple Health source app and the iPhone are
separate series, and the auto series chooses per day (§7.3).

## 3. Shared rules and pragmatic defaults

Wellbeing data favours usability over clinical strictness:

- Raw values, raw units, offsets, quality flags and provenance are stored as received.
- Derived rows apply the defaults below instead of discarding data.
- A row that relies on a default carries a marker (`unit_basis='default'`, `offset_assumed`, or a flag).
- Inputs that are still excluded are counted by reason in the refresh report, never dropped silently.
- Clinical evidence is not affected.

Pure rules are in `wellbeing/common.py`.

### 3.1 Inputs

A derivation reads observations that are wellbeing, preferred (`is_preferred`), valid
(`quality_status='valid'`), and whose instant (or, for day-precision rows, collection
date) lies in the batch window. Every ingest source is accepted, including `manual_entry`.
Weight, BP, heart rate and SpO₂ also need qualifier `=` and a numeric value.

### 3.2 Time, offsets and the home time zone

| Rule | Detail |
|---|---|
| Instants | Stored in UTC. The device offset string is kept in `timezone_name`. |
| One offset parser | `common.parse_offset`: `±HH:MM`, `±HHMM`, `±HH` (optionally prefixed `UTC`/`GMT`), `Z`/`UTC`/`GMT` = 0. Minutes 0–59, total within ±14:00. Anything else counts as missing. |
| Fallback | A missing or invalid offset uses the subject's home time zone (§5) at that instant. The row is marked `offset_assumed` (column and/or flag). Unknown zone names count as UTC. |
| Local day | The day of a row is the local date of its instant under the offset used. Day-precision rows use their collection date. |
| Stored offset | Derived rows store `utc_offset_minutes` (−840..840) where the table has it. |
| Day limits | Days lie between 1900-01-04 and 2099-12-29. |

### 3.3 Intervals crossing local midnight

An interval value (for example an activity count) that crosses local midnight is split at
midnight, proportionally to duration. The parts add up to the original value exactly (the
last part takes the rounding remainder) and carry the flag `split_at_midnight`.
Implemented in `common.split_at_midnight` for a future importer of device exports; no current
code calls it. The Apple Health series are split at every local hour instead (§4.8).

### 3.4 Units

| Rule | Detail |
|---|---|
| Canonical units | Body weight and muscle mass kg; fat and water %; BP mmHg; heart rate bpm; SpO₂ %; move kcal; exercise min; steps count. No imperial support. Body weight is always kg. |
| `unit_basis` | `source` when the source confirmed the canonical unit; `default` when the unit is unverified (canonical unit assumed). |
| Other confirmed units | Excluded, with no conversion (reasons `unit_not_kg`, `unit_not_bpm`, `unit_not_%`). |
| Bucket marker | Weight, heart-rate and SpO₂ buckets report `unit_defaulted` when any day used a default unit. |

### 3.5 Series keys

Every derived row belongs to one series, identified by `source_key`: sha256 of the
canonical JSON (sorted keys, compact) of `{metric, ingest_source, device_code,
source_code}`; heart rate, resting heart rate and SpO₂ add `raw_unit`. The method version
is not part of the key, so keys (which appear in UI URLs) survive method changes. Rows
without device or source code are excluded from derived stats (`missing_device_or_source`).
A missing ingest source counts as `huawei_health_export`.

### 3.6 Ties, overlaps and duplicates

| Case | Rule | Marker |
|---|---|---|
| Overlapping sleep sessions | Keep the session with the most asleep time; drop those it overlaps | `overlap_resolved`, `inputs_discarded`, `conflict_count` |
| Overlapping sleep stages | The later-recorded stage (higher observation id) wins the overlap; the earlier one is cut | `overlap_resolved`, `inputs_discarded` |
| Weight: different values at the latest instant of a day | Mean of the tied values | `tie_averaged` |
| Heart rate / SpO₂: different values at one instant | The later-recorded sample is used | `tie_resolved` |
| Identical duplicates | Collapse to one | counted as `duplicate_instant` (heart rate, SpO₂) |

### 3.7 Flags

Flags are a `TEXT[]` from a fixed vocabulary (`wellbeing.valid_flags`, mirrored by
`common.FLAGS`). They are hints and never hide data.

| Flag | Set on |
|---|---|
| `offset_assumed` | Sleep nights, weight days, BP readings, heart-rate and SpO₂ days, resting heart rate |
| `overlap_resolved` | Sleep nights and stage pieces |
| `tie_averaged` | Weight days |
| `tie_resolved` | Heart-rate and SpO₂ days |
| `low_coverage`, `inputs_discarded` | Sleep nights (§4.2) |
| `paired_by_time` | BP readings put together from two synced samples (§4.4) |
| `sessions_from_stages` | Sleep nights whose sessions were built from stages (§4.1) |
| `partial` | Activity rows (from import); sleep rows of methods before `sleep-v6` until refreshed |
| `split_at_midnight` | Pieces of a split interval (§3.3) |
| `unit_defaulted`, `conflicting_snapshots`, `missing_or_invalid_source_value`, `source_merged_fields`, `source_merged_steps`, `source_merged_calorie` | Activity import quality flags carried from the source data |

### 3.8 Method versions

`common.METHODS` names the method written by the refresh:

| Metric | Method |
|---|---|
| Sleep | `sleep-v7` |
| Weight | `weight-v5` |
| Blood pressure | `bp-v3` |
| Heart rate (dynamic and resting) | `heart-rate-v2` |
| SpO₂ | `spo2-v1` |
| Activity (reported, not recomputed) | `activity-v1` (`common.ACTIVITY_METHOD`) |
| Apple Health activity series (rebuilt by the import) | `apple-health-sync-v1` |

A refresh replaces every derived row of its range whatever its method, so a method change
leaves no old rows behind after a full refresh. Reads never filter by method.

## 4. Metric derivations

### 4.1 Sleep

Module `wellbeing/sleep.py`, method `sleep-v7`.

| Step | Rule |
|---|---|
| Inputs | `sleep.session` with value text `recorded_sleep_session` and `sleep.stage`, both with unit `interval`. Series = (ingest source, device, source). |
| Stage labels | `PROFESSIONAL_SLEEP_DEEP`→`deep`, `_SHALLOW`→`light`, `_DREAM`→`dream`, `_WAKE`→`awake`, `_NOON`→`nap`, anything else→`unknown`. `dream` is the source label and is not asserted to be REM. Apple Health: `AsleepDeep`→`deep`, `AsleepCore`→`light`, `AsleepREM`→`dream`, `Awake`→`awake`, `AsleepUnspecified` and anything else→`unknown` (recorded mappings, not renames). |
| Sessions from stages | A series with stages but no session observations (Huawei Health writes only stages to Apple Health) gets sessions built from its stages: stages less than 60 minutes apart form one session, from the first start to the last end, at most 24 h. The night carries `sessions_from_stages`. |
| Asleep | `deep`, `light`, `dream`. `nap` is a label and is never asleep. |
| Session merge | Sessions sharing (start, offset) merge into one; the end is the latest end. Extra distinct ends count as `boundary_variant_count`. |
| Exclusions | End ≤ start (`invalid_interval`), longer than 24 h (`session_over_24h`), session value text other than `recorded_sleep_session` (`not_a_session`), missing device/source. |
| Offset | Recorded offset, else the home time zone at the session end (`offset_assumed`). |
| Overlapping sessions | Keep the session with the most contained asleep time; ties: the longer session, then the earlier start. Sessions it overlaps are dropped. |
| Night | Day = local date of the session end (the wake day). All kept sessions of that day form the night. |
| Stages | A stage belongs to the kept session that fully contains it. Exact duplicates (start, end, label) merge. Overlaps: later-recorded stage wins (§3.6). |
| Day totals | Over all kept sessions of the night: `sleep_ms` = deep + light + dream (NULL without an asleep stage); `awake_ms`, `nap_ms`, `unknown_ms`; `session_ms`; `covered_ms` = stage-covered time. |
| Counts | `session_count`; `conflict_count` = dropped sessions + resolved stage overlaps; `awakening_count` = asleep→awake→asleep transitions per session, always computed. |

Stored in `sleep_days` → `sleep_sessions` (+ `sleep_session_observations`) and
`sleep_intervals` (with `session_ordinal`) → `sleep_interval_observations` (role `stage`
or `session`).

### 4.2 Sleep day timing and stage coverage

Computed at refresh for the night's main session and stored on `sleep_days` (migration
`006_sleep_coverage.sql`).

| Value | Definition |
|---|---|
| `main_session` | Ordinal of the session with the most asleep time; ties: the longer session, then the lower ordinal. The UI draws this stored session. |
| In bed | Start and end of the main session. |
| `sleep_onset_at` (fell asleep) | Start of the first asleep stage of the main session. |
| `final_wake_at` (woke up) | End of the last asleep stage of the main session. Later awake, nap or unknown time is excluded. |
| Asleep span | Woke up − fell asleep. Awake periods inside the span count towards it but not towards the asleep total. |
| `utc_offset_minutes` | The main session's offset: the night's local clock. |
| `stage_coverage` | Stage-covered time of the main session ÷ its length × 100, truncated to one decimal (`NUMERIC(4,1)`). Any label, including `unknown` and `nap`, counts as covered. |

Onset and final wake are both NULL when the main session has no asleep stage. Other
sessions (naps) never move the onset or the final wake.

| Flag | When |
|---|---|
| `low_coverage` | `stage_coverage` < 80. Exactly 80.0 is not low. |
| `inputs_discarded` | A session was dropped or a stage cut by an overlap; a stage with an invalid interval starts inside a kept session; or a stage overlaps a kept session without being contained in it. |

A CHECK on `sleep_days` forbids `partial` on rows with `stage_coverage` and ties
`low_coverage` to the value. The UI fades a night or bucket only for `low_coverage` and
`inputs_discarded`, with the reason on hover and focus.

### 4.3 Weight and BMI

Module `wellbeing/weight.py`, method `weight-v5`.

| Step | Rule |
|---|---|
| Inputs | `body_weight`, qualifier `=`, any ingest source. Manual entries form their own series (ingest `manual_entry`, device and source `manual`). |
| Unit | Always kg (§3.4). |
| Exclusions | Missing device/source, confirmed non-kg unit (`unit_not_kg`), value ≤ 0 (`invalid_value`), no instant and no date (`no_time`). |
| Day | Local date of the instant (home time-zone fallback). Day-precision manual entries use their date and order by entry time (`source_files.imported_at`). |
| Daily value | Per day and series the latest sample wins. Several different values at that instant give their mean (`tie_averaged`, no single `observation_id`); the mean keeps two more decimals than the inputs, without trailing zeros. |
| Samples | Every sample of the day is kept in `weight_samples`. |

BMI is computed at read time and never stored: weight of the day ÷ (height in effect that
day in m)², one decimal, half up. The height in effect is the profile entry with the
greatest `effective_date ≤ day` (newest revision). The CDC adult category (Underweight
< 18.5, Healthy weight < 25, Overweight < 30, else Obesity, from the unrounded BMI) needs
a birth date and an age of at least 20 that day. `bmi_unavailable` names the reason:
`no_weight`, `height_required`, `category_needs_birth_date`, `category_needs_age_20`.

### 4.4 Blood pressure

Module `wellbeing/blood_pressure.py`, method `bp-v3`.

| Step | Rule |
|---|---|
| Pairing | Systolic and diastolic come from the same source record, exactly one of each, with the same instant, device, source and ingest source, and 0 < diastolic < systolic. Everything else is counted as `unpaired_or_invalid`. |
| Pairing by time | Only Apple Health samples (`apple_health_sync`), where systolic and diastolic are separate, unlinked samples that can arrive in different batches: same source app, device, start and end, exactly one of each, 0 < diastolic < systolic. The reading carries `paired_by_time` and never a pulse. Several values at one instant stay unpaired and counted. The schema (017) refuses such a pair without the flag or from another ingest source |
| Units | mmHg: confirmed → `source`, unverified → `default`; another confirmed unit excludes the pair. |
| Pulse | Optional: from the same record and instant, when exactly one of `ecg.mean_heart_rate`, `heart_rate.resting`, `heart_rate.dynamic` exists with a positive value and an acceptable bpm unit. |
| Day | Local date under the systolic offset (home time-zone fallback, `offset_assumed`). |
| Keys | `source_key` from (ingest, device, source). `pair_key` = sha256 of the record hash (by time: of both record hashes) and both semantic keys, stable across rebuilds. |

Categories are computed at read time from one threshold table (`reference.BP_THRESHOLDS`),
which drives both the classification and the chart bands. Checked top-down, first match
wins:

| Category | Systolic | Diastolic |
|---|---|---|
| Severe | > 180 | or > 120 |
| Stage 2 | ≥ 140 | or ≥ 90 |
| Stage 1 | ≥ 130 | or ≥ 80 |
| Elevated | ≥ 120 | — |
| Normal | otherwise | |

A separate `low` indicator is set when systolic < 90 or diastolic < 60. Exactly 180/120 is
Stage 2. A category needs a birth date and an age of at least 18 that day (`unavailable`:
`birth_date_required`, `below_adult_age`). Policy string
`aha-adult-2025-08-14-low-indicator-v2`.

### 4.5 Heart rate

Module `wellbeing/heart_rate.py`, method `heart-rate-v2`.

| Part | Rule |
|---|---|
| Dynamic samples | `heart_rate.dynamic` with an instant (`no_instant` otherwise), value > 0, bpm unit rule. Day = local date per sample. Series includes the raw unit. |
| Same instant | Equal values collapse to one (lowest id). Different values: the later-recorded sample is used, the day is flagged `tie_resolved`. Extra samples count as `excluded_count` and `duplicate_instant`. |
| Day row | `minimum`, `maximum`, `value_sum`, `sample_count`, `excluded_count` in `heart_rate_days`. The day chart derives the samples of its day from the observations with the same rules (`samples_of_day`). The mean is `value_sum / sample_count` at read time, an unweighted sample mean (`statistic: sample_mean_not_time_weighted`). |
| Resting | `heart_rate.resting`: per day and series the latest value (rows with an instant before day-precision rows, then highest id) → `resting_heart_rate_days`. |

### 4.6 SpO₂

Module `wellbeing/spo2.py`, method `spo2-v1`. Same rules as dynamic heart rate for
`oxygen_saturation`: unit %, values in (0, 100] (above 100 is `invalid_value`), one sample
per instant. Stored in `spo2_days`; the day chart derives the samples, which keep their offset and
`offset_assumed`.

### 4.7 Body composition and manual measurements

Body composition is measured over time and is not part of the profile. Migration 003
removed the per-day profile muscle-mass table (it refuses to run when the table holds
rows).

| Measurement | Model |
|---|---|
| Body weight | `body_weight`, kg; derived series (§4.3) |
| Body fat | `body_composition.fat_percentage`, % |
| Waist circumference | `body_composition.waist_circumference`, cm (manual entries, at most 300; 012); used by the metabolic syndrome criteria ([clinical.md](clinical.md) §5a) |
| BMI | Computed at read time (§4.3) |
| SpO₂ | `oxygen_saturation`, %, shown under Body (§4.6) |

**Manual entry.** `POST /api/wellbeing/body/measurements` calls
`wellbeing.add_body_measurement()` (SECURITY DEFINER, `health_web_write`, lock
`body_measurements`). One entry writes:

- a source file `manual/<uuid>` (kind `manual entry`, sha256 and size of the entry JSON);
- a source record of type `manual entry` whose payload names the actor (`entered_by`) and the entry time (`entered_at`);
- a wellbeing observation: origin `manual`, ingest `manual_entry`, confirmed canonical unit, day precision, device and source `manual`.

Validation: kg in (0, 1000], % in (0, 100], at most 2 decimals, day from 1900-01-01 to
tomorrow. Rejected entries answer 400 `invalid_measurement`. Entries are never edited; a
newer entry for the same day wins in reads. A body-weight entry also queues a
`refresh_wellbeing` job for weight on that day, inside a savepoint. When the queue is full
the entry is still saved and the response says `refresh: {queued: false, reason:
"queue_full"}`.

**Reads.** Body composition is read straight from the observations (no derived table):
per day and series the latest value. The day is the collection date, else the UTC date of
the instant. Buckets show the latest day of the bucket plus `minimum`/`maximum` and the
`origins` present. The auto source picks per day the series with the most entries.

### 4.8 Activity

Module `wellbeing/activity.py`. Activity is primary data, read as stored. Responses
report `method: "activity-v1"`.

| Topic | Rule |
|---|---|
| Rings | `activity_days`: `move` (kcal) and `steps` (count) per series and day. Exercise minutes of old exports stay stored but are not read: Apple Health has no such value from other apps, and workouts cover both sources. `value_num` is NULL with an `unavailable_reason` when the source had no usable value. |
| Goals | From the profile (§5); defaults when unset. Move and steps only. The current goal applies to every date. |
| Hours | `activity_hours`: up to 26 hourly buckets for one local day. `hourly_complete` is true when the buckets are contiguous from local 00:00 to the next local 00:00 and the list is not truncated; `partial` hour flags do not matter. `hourly_conflict` reports overlapping hours. `hourly_total` and `day_total` are reported side by side. |
| Workouts | Workouts shorter than 2 minutes are hidden from lists and counted as `hidden_workouts`; a NULL duration counts as reported. The breakdown gives workouts, duration and duration share per type, per day from the source the workout series uses. |
| Workout series | Metric `workouts`: number of workouts and active minutes (pauses excluded) per bucket, from the view `workout_days`; no goal. The auto source is chosen per day: most workouts, then the longest time, so a workout recorded by two apps counts once. Year and longer show monthly totals |
| Synced workouts | One row per preferred `activity.workout` observation, on the local day it starts (home time zone, `offset_assumed`): type, `duration`, `totalEnergyKcal` and `totalDistanceMeters` as reported; numbers that are missing, negative or not finite stay NULL. The key comes from the source app and its sync identifier, so it survives a rewrite by the app. GPS routes are never stored |
| Workout heart rate | Stored as `[epoch_ms, bpm]` pairs. Reads return `{t, bpm}` with `t` = seconds since the workout start. Entries that are not a pair of numbers with 0 < bpm ≤ 1000 are skipped and counted in `excluded`. At most 5000 samples (`truncated`). A synced workout has no curve or pulse of its own: samples, average (unweighted mean) and maximum come from the same app's `heart_rate.dynamic` samples between its start and end, read at request time and marked `pulse_basis: heart_rate_samples`. `maximum_pulse` comes from the raw `summaryData.maxHeartRate` when it is an integer in 1..1000. |
| Flags | Informational; never hide a value. |
| Apple Health series | Rebuilt by the import (`device_sync/activity.py`) from the preferred `activity.*` observations, one series per (device, source app): each sample split at local hour boundaries by duration (the last piece takes the rounding remainder; steps stay whole), local time from the home time zone (`offset_assumed` on hours), hour sums in `activity_hours`, day sums in `activity_days`. An hour names its first contributing record (`record_id`); there are no evidence links per sample, as the preferred observations of the series in that hour are the contributing ones. A rebuild replaces only Apple Health series rows, workouts included. |

## 5. Profile

Module `profile.py`. A profile belongs to one subject and is shared by clinical and
wellbeing views.

| Part | Stored in | Current value |
|---|---|---|
| Display name | `health.subjects.display_name` | The column |
| Home time zone | `health.subjects.home_timezone` | IANA name, default `UTC` |
| Birth date | `profile.entries` kind `birth_date` | Latest revision; NULL clears it. Range 1900-01-01..today. |
| Height | `profile.entries` kind `height` | For a day: greatest `effective_date ≤ day`, then latest revision. NULL marks it unknown from that date. 0 < height ≤ 500 cm, ≤ 2 decimals, effective date ≤ today. |
| Activity goals | `profile.activity_goal_entries` | Latest revision, else `DEFAULT_ACTIVITY_GOALS` (move 230 kcal, steps 10000). Move 1..10000, steps 1..100000. |

"Today" is the current date in the subject's home time zone, computed by the database.

**Writes.** `profile.add_entry()` and `profile.add_activity_goals()` are SECURITY DEFINER
functions with optimistic concurrency. The caller passes the revision it last saw for that
table (`expected_revision`). Results: `saved` with the new revision, `conflict` with the
current revision (HTTP 409 `profile_conflict`), or `invalid` (HTTP 400
`invalid_profile_entry`). Revisions are per table and subject: a height edit conflicts
with a concurrent birth-date edit, not with a goal edit. Tables are append-only.

The home time zone is changed through `health.update_subject()`, which checks the name
against the database's IANA list (400 `invalid_timezone`). It is not revisioned; the last
write wins. Changing it does not recompute derived stats: run `stats refresh` afterwards.

**Effect on wellbeing.** The home time zone is the offset fallback of the refresh (§3.2)
and defines "today" in the overview. Birth date gates BP categories (age ≥ 18) and BMI
categories (age ≥ 20). Height drives BMI. Goals drive the activity goal line. Apart from
the time zone, the profile does not influence refresh output.

CLI: `profile show`, `profile history`, `profile set-birth-date`, `profile set-height`,
`profile clear-height`, `profile set-goals`, `profile set-timezone`
([cli.md](../cli.md)).

## 6. Stats refresh

### 6.1 Algorithm

`wellbeing.refresh.refresh(conn, subject, metric, start, end)` runs as
`health_stats_writer`. Each metric module provides a `SPEC` with `load`, `derive` and
`write`.

| Topic | Rule |
|---|---|
| Metric | `all` or one of `sleep`, `weight`, `blood_pressure`, `heart_rate`, `spo2`, `activity`. `activity` rebuilds the Apple Health activity series only (§4.8; full history or a range, chunks of 31 days, lock `activity_import`); activity from a device export is primary data and stays as imported. |
| Range | `start` and `end` inclusive, both or neither, at most 3661 days. Without a range: the full history, from the min/max of the metric's input observations and of its existing derived rows, widened by one day each side, so stale rows are removed too. |
| Lock | A session advisory lock per metric from `ops.lock_ids`: `sleep_refresh`, `weight_refresh`, `bp_refresh`, `heart_rate_refresh`, `spo2_refresh`. |
| Batches | Start with 31 days. While the input count exceeds the metric's soft cap, halve the batch (a one-day batch is always processed). After a batch with fewer than a quarter of the cap, double it (at most 366 days). A refresh never fails because of volume. |
| Caps | Sleep, weight, BP 20 000 inputs; heart rate, SpO₂ 60 000. |
| Margin | Inputs are read with a margin around the batch (sleep 2 days, others 1) so offsets and cross-midnight sessions are seen; only days inside the batch are written. |
| Replace | One committed transaction per batch: delete every derived row of the batch's days for that metric whatever its `method_version` (children cascade), then insert the new rows. Re-running gives the same rows. |
| Report | Per metric: `method`, `start`, `end`, `batches`, `inputs`, `rows_written`, `rows_deleted`, `excluded` (counts by reason), `flags` (counts). |

Exclusion reasons: `missing_device_or_source`, `invalid_interval`, `not_a_session`,
`session_over_24h`, `unit_not_kg`, `unit_not_bpm`, `unit_not_%`, `invalid_value`,
`no_time`, `no_instant`, `duplicate_instant`, `unpaired_or_invalid`.

`refresh.status(conn, subject)` lists per derived table: rows, first and last day, methods
present and the last refresh time.

### 6.2 Running it

```bash
# host, repository root: refresh everything of the default subject
docker compose run --rm tools stats refresh
# host, repository root: one metric and range
docker compose run --rm tools stats refresh --subject default --metric sleep --start 2024-01-01 --end 2024-01-31
# host, repository root: derived tables, methods and last refresh
docker compose run --rm tools stats status
# host, repository root: queue the same work for the worker
docker compose run --rm tools jobs request refresh_wellbeing --reason "rebuild after bundle load" --params '{"metric": "all"}'
```

Progress goes to stderr by default, one timestamped line per step: the lock wait (each
metric takes its advisory lock; while the worker or another refresh holds it, the command
says `waiting for lock …` and blocks), the history range, every batch with the share of days
done and the time so far, and a summary per metric. `--quiet` turns it off; the final table
stays on stdout. The lines carry metric names, days, counts and durations only, never values.
The worker logs the same lines (`log.info`) for `refresh_wellbeing` jobs and the device sync
import.

The `refresh_wellbeing` job (`jobs.refresh_wellbeing`) calls the same function for the
job's subject. Its parameters are checked by `ops.request_job`: `metric` as above,
optional `start`/`end` (both or neither, `YYYY-MM-DD`, at most 3661 days). The queue holds
at most 4 queued or running jobs. Bad requests fail the job with `validation_failed`. See
[worker-and-jobs.md](../components/worker-and-jobs.md) and [cli.md](../cli.md) (`stats
refresh`, `stats status`, `jobs request`).

Run a full refresh after a bundle load, after changing the home time zone, and after a
method change.

## 7. Read API

### 7.1 Common rules

| Topic | Rule |
|---|---|
| Access | Reads under `/api/wellbeing` need role `reader` and use `health_web_read`. The manual entry needs `user` and uses `health_web_write`. All routes are subject-scoped: admins choose with `?subject=`, others see their own subject. |
| Ranges | `start` inclusive, `end` exclusive, UTC calendar dates, 1..3661 days, at most 400 buckets. Resolution `day`, `week` (ISO, Monday) or `month`; activity also `hour` (exactly one day). Invalid ranges → 400 `invalid_range`; malformed parameters → 422. |
| Values | Decimals are exact strings; durations are integer milliseconds. Series responses name `method`, `unit`, `sources` and `selected_source`. |
| Snapshot | Each read runs in one REPEATABLE READ snapshot with a 5 s statement timeout. |
| Empty | Day reads without data answer their shape with `summary: null`. With no schema, reads answer an empty shape. |
| Not found | 404 `interval_not_found` (sleep evidence) and `workout_not_found`. |

### 7.2 Endpoints

| Method and path | Parameters | Returns |
|---|---|---|
| GET `sleep/series` | `start`, `end`, `resolution`, `source` | Per bucket: recorded/observed days, mean sleep and session time, sessions, conflicts, mean awakenings, `mean_asleep_span_ms`, `mean_stage_coverage`, `min_stage_coverage`, `low_coverage_days`, `inputs_discarded_days`, flags with `flag_reasons`; onset and final wake only for a bucket of one night |
| GET `sleep/graph` | `day`, `source` | Summary with timing (`sleep_onset_at`/`final_wake_at` as ISO with the night's offset, `*_local` `HH:MM`, `asleep_span_ms`, `stage_coverage`, `flag_reasons`, `in_bed_{start,end}_{at,local}`), sessions (≤ 100), `main_session`, compact segments `[ordinal, session, stage, start_ms, end_ms]` (≤ 5000 intervals) |
| GET `sleep/timing` | `start`, `end` (≤ 7 days), `source` | Sessions (≤ 100) with asleep/awake/nap/unknown segments (≤ 1000) per wake day; auto = the range's source with the most stage time |
| GET `sleep/evidence` | `day`, `source`, `ordinal` | ≤ 20 citations (role, path, sha256, record key, type) of one interval |
| GET `weight/series` | series parameters | Per bucket: weight of the latest recorded day (`value_num`, `latest_day`), `minimum`, `maximum`, samples, `unit_defaulted` |
| GET `weight/day` | `day`, `source`, `after` (observation id), `limit` ≤ 100 | Summary, BMI and category, change from the previous recorded day of the series, samples, ≤ 20 citations of the chosen sample |
| GET `body/series` | `measurement`, series parameters | Body measurement series (§4.7) |
| GET `body/latest` | — | Newest value of every body measurement |
| POST `body/measurements` | `{measurement, day, value}` | Manual entry (§4.7): `{status, observation_id, metric, unit, day, value, entered_at, entered_by, refresh}` |
| GET `bp/series` | series parameters | Per bucket: latest reading with its category, count, extremes, means; `extent` (min diastolic, max systolic); `reference` (thresholds, bands, policy) |
| GET `bp/day` | `day`, `source`, `after` (pair key), `limit` ≤ 100 | Readings of the day (classified), the current reading (latest of the series over all history), four all-history extremes, ≤ 20 citations (first page) |
| GET `heart-rate/series` | series parameters | Per bucket: min, max, sample mean, samples; `resting` buckets of the same range (auto source) |
| GET `heart-rate/day` | `day`, `source` | Day summary, ≤ 2000 samples, the day's resting heart rate (source with most samples) |
| GET `spo2/series`, `spo2/day` | as heart rate | Same shape; samples with offsets |
| GET `activity/series` | `start`, `end`, `metric` move/steps/workouts, `resolution` hour (not for workouts)/day/week/month, `source` | Buckets (total, average, observed/unavailable days), summary, workout breakdown, `goal`, `goal_is_default`; hour: buckets with local time, `hourly_complete`, `hourly_total`, `day_total` |
| GET `activity/day` | `day`, `source`, `after` (workout key), `limit` ≤ 100 (default 50) | Ring values with goals, reported workouts (paged), `reported_workouts`, `hidden_workouts` |
| GET `activity/workout` | `source`, `workout` | One workout with summary values, raw values and its source record |
| GET `activity/workout-heart-rate` | `source`, `workout` | Heart-rate track (§4.8), average and maximum pulse |
| GET `{metric}/view` | `window`, `anchor`, `source`, `activity_metric`, `measurement` | One chart (§7.4) |

All paths are under `/api/wellbeing/`. Profile routes are under `/api/profile`:

| Method and path | Role | Body or query |
|---|---|---|
| GET `/api/profile` | reader | Current profile: subject, display name, home time zone, today, birth date and age, height effective today, goals, revision |
| GET `/api/profile/history` | reader | `table=entries\|activity_goals`, `before`, `limit` (default 50, ≤ 100) |
| POST `/api/profile/entries` | user | Birth date or height entry with `expected_revision` |
| GET `/api/profile/activity-goals` | reader | `{revision, move_kcal, steps, is_default, recorded_at, recorded_by}` |
| POST `/api/profile/activity-goals` | user | `move_kcal`, `steps`, `expected_revision` |
| PUT `/api/profile/timezone` | user | `home_timezone` |

The actor of every write is the verified identity (`google:<email>` or `local:<name>`).
Bodies reject unknown fields and never carry the subject.

### 7.3 Sources and the auto series

`source` is a 64-hex series key or `auto`. Without `source`, a metric with one series
answers as that series; with several it answers as `selected_source: "auto"`.

The auto series uses, per day, the source with the most data that day; ties go to the
lowest key:

| Metric | Most data means |
|---|---|
| Sleep | Most recorded stage time, then the longer session time |
| Weight, heart rate, SpO₂ | Most samples |
| Blood pressure | Most readings |
| Activity | The phone's own counts (Apple Health source `com.apple.health.<device>`) last, then a value present, then the largest value. So the watch (Huawei Health, export or Apple Health) wins every day it has data and the iPhone fills days without it; sources are never mixed within a day |
| Body measurements | Most entries |

Each bucket carries `source_key` (the source that supplied most of its days) and
`mixed_sources`. Day reads with `auto` or no source use the day's best source by the same
rule. `sources` lists at most 100 series with device and source codes, `first_day` and
`last_day` over the whole history, and `rows` in the requested range.

### 7.4 Chart views and series resolution per window

`GET /api/wellbeing/{metric}/view?window=&anchor=` (`wellbeing/views.py`) returns in one
response the window bounds, the series at the window's resolution, the sources, the
`extent`, goals or the BP reference, and the window's extras.

Window bounds are UTC calendar dates: Day = the anchor; Week starts Monday; Month starts on
the 1st; Year, 3 Years and 10 Years end with the anchor's year and start on 1 January of
the first year.

| Metric | Day | Week | Month | Year | 3y | 10y | Extras |
|---|---|---|---|---|---|---|---|
| `sleep` | graph of the night + last 7 days at day resolution | day | day | day | week | month | Day: 7-day timing; Week: timing of the dominant source; Month and Year: the previous period at day resolution (`comparison`) |
| `weight` | 10-year lookback at month resolution + day detail | day | day | day | week | month | — |
| `body` | 10-year lookback at month resolution + entries of the day | day | day | day | week | month | `latest` value of the measurement |
| `bp` | not offered (400 `window_not_supported`) | day | day | day | week | month | `reference` |
| `heart-rate`, `spo2` | day samples | day | day | month | month | month | — |
| `activity` | hours + day detail | day | day | month | month | month | `goals` |

### 7.5 Overview

`GET /api/overview` includes a fixed wellbeing part: `{available, today, weight,
blood_pressure, sleep, activity: {goals, today, yesterday}, resting_heart_rate, spo2,
body}`. `today` is the date in the home time zone. Each value has its date, `source_key`,
ingest `source` and `domain: "wellbeing"`. Weight adds BMI and category, blood pressure its
category and policy, sleep its timing and coverage, activity the goal per ring. Absent
values are `null`; `available` is false when nothing is present.

## 8. UI views

The Wellbeing menu has three pages:

| Page | Route | Content |
|---|---|---|
| Activity | `/wellbeing/activity` | Move and steps against goals, hours on Day; Workouts: active time and count per period, split by type, the day's workouts with pulse and heart rate |
| Sleep | `/wellbeing/sleep` | Night graph and timing, period charts, faded nights for `low_coverage` / `inputs_discarded` |
| Body | `/wellbeing/body/:tab` | Tabs Weight, Body composition, Blood pressure, Heart rate, SpO₂; manual measurement form |

Every chart has the windows Day, Week, Month, Year, 3 Years and 10 Years, and issues one
view request per chart (§7.4). Goals and profile values are edited on `/profile`. Screen
details and chart rules are in [web-app.md](web-app.md).

## 9. Tests

```bash
# host, repository root: wellbeing unit and database tests (synthetic data, throwaway containers)
bash tests/backend/run_backend_tests.sh -k wellbeing
```

`tests/backend/test_wellbeing_unit.py` covers the pure rules (offset parser, source keys,
units, means, midnight split, sleep overlap/timing/coverage, weight ties, BP thresholds and
pairing, heart rate and SpO₂, BMI, ranges, auto source, windows, `hourly_complete`,
workout samples, flag vocabulary). `tests/backend/test_wellbeing_db.py` seeds synthetic
data, runs `stats refresh` and the job, and checks derived rows, idempotence, reads, the
role matrix, manual entries and index use of the series queries. Profile tests are in
`test_profile_unit.py` and `test_profile_db.py`.

## 10. Limits and known gaps

- Importing new device exports is not supported; export data arrives only through bundles.
- Apple Health blood pressure is stored but not paired: Apple Health sends systolic and diastolic
  as separate samples, and pairing (§4.4) needs both in one source record. Full tier only.
- Apple Health types without a use here (lean body mass, BMI, walking distance) are kept as
  source records only.
- Huawei export data and the same watch's data through Apple Health are separate series for the
  overlapping period; the auto series picks one per day.
- Changing the home time zone does not queue a refresh. Until one runs, the Day charts of heart rate and SpO₂ show samples by the new zone and the day summary by the old one.
- Activity goals are not time-effective: the current goal applies to every date.
- Activity has no refresh and no rebuild from source records; responses report the constant `activity-v1`.
- Rows without device or source code are excluded from derived stats (counted, not stored).
- Body composition reads use the UTC date of the instant for rows without a collection date (device rows), not the recorded offset.
- Clinical body-composition values are not shown in the Body charts.
- There are no plausibility ranges for outlier values.
