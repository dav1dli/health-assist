# Spec: Wellbeing sample storage (packed days)

Status: step 1 of §8 implemented (December 2026, migration 020); nothing is packed yet. Clinical data is not affected.

## 1. Goal

Dense device samples stop growing the database by 0.7 GB and more per person and year. Every
sample stays exact and readable; long ranges keep using the daily summaries.

Measured with synthetic data at the real rate (§6 of [apple-health-sync.md](apple-health-sync.md):
1,140 samples per day; heart rate, active energy, steps, sleep; no SpO₂ or workouts), per person
and year:

| Part | Today | Packed |
|---|---|---|
| Rows per sample (`source_records`, `observations`, `observation_sources`) | 634 MB | 0 |
| Day chart copies (`heart_rate_samples`) | 38 MB | 0 |
| Packed days, with sample ids | — | 13 MB |
| Stored batches (gzip) | 24 MB | 24 MB |
| Summaries, hourly activity, sleep stages | about 32 MB | about 27 MB |

Ten years: about 7.4 GB today; about 0.7 GB packed, including 30 days of full rows (estimate).

## 2. Decisions

| Topic | Decision |
|---|---|
| Stages | 0–30 days: full rows. Older: one packed row per day and series, exact values. No averaging: 7/30/90-day tiers of averages would save about 0.1 GB in ten years and lose peaks. Coarser points for old days are a display choice |
| Window | 30 days, by the UTC day of the sample's start |
| Packed | Apple Health sync only: `heart_rate.dynamic`, `oxygen_saturation`, `activity.steps`, `activity.move`, `activity.exercise`, `sleep.session`, `sleep.stage` |
| Never packed | Clinical data; weight, body composition, blood pressure, resting heart rate, workouts (few rows); Huawei export data (its source records are the only copy) |
| Source of truth | `device_sync.batches`, verbatim. Batches are never deleted once days are packed |
| Summaries | Kept forever, rebuildable from packs |
| Database | Plain PostgreSQL; no TimescaleDB, no partitions |

This replaces the backlog decision "no pruning of raw copies": the copies go, the samples stay.

## 3. Pack

New carried table `wellbeing.sample_packs`, one row per subject, UTC day, metric, ingest source,
device, source app, unit, raw unit, unit status and flags. The UTC day makes packs independent
of the home time zone.

| Column | Content |
|---|---|
| `start_ms[]`, `duration_ms[]` | Offset from the UTC day's start; length |
| `value_num[]` or `value_text[]` | Exact value, or the sleep stage |
| `sample_ids[]` | Apple Health UUIDs: needed to recognise later deletions and repeats |
| `status[]` | preferred, superseded or deleted |
| `file_no[]`, `files[]` | The source file (batch) of each sample |
| `sample_count`, `packed_at` | Count, time |

All arrays have the same length (CHECK) and are in the order of the original observation ids, as
ties are decided by "later recorded" ([../reference/wellbeing.md](../reference/wellbeing.md) §3.6).

## 4. Packing a day

A day is packed when it is older than 30 days, no batch touched it for 3 days, and neither it
nor a neighbouring day is marked in `device_sync.rebuild_days`. One transaction per day, under
the `device_sync_import` lock:

1. Read the day's batches again. Every sample must be found with the same record hash;
   otherwise the day stays as it is and is reported.
2. Write the packs. Read them back and compare count, values, times and status with the rows.
3. Delete the evidence links and rows of these samples. `health.source_files` stays.
4. Rebuild the summaries from the packs and compare them with the stored ones; a difference
   rolls the day back.

The worker login has no DELETE on `health.*`; the delete is a SECURITY DEFINER function that
accepts only the metrics and ingest source of §2 and repeats check 2 itself.

## 5. Reading

One SQL function, `wellbeing.samples(subject, metrics, from, to)`, returns rows and, from step 2,
packed samples in one shape. These readers moved to it before anything is packed:

| Reader | Change |
|---|---|
| Stats refresh (`load`, input counts) and activity rebuild | History bounds need no change: they include the summaries. Otherwise a refresh, a method change or a time zone change would erase the summaries of packed days |
| Day chart, heart rate and SpO₂ | Read from the function with the tie rule of §3.6; the copies `heart_rate_samples` and `spo2_samples` are gone (derived, not in bundles) |
| Workout pulse | Reads packed heart rate too; no separate copy is needed |
| Sleep evidence (step 2) | Cites the packed samples' source files |
| Agent coverage, history, summary | Include packed samples. `id` is null and citations name file, hash and sample id |
| `db check`, job counts (step 2) | Count packed samples separately |

The activity rebuild reads all samples before the end of its range, because a long one may reach into
it. For packs step 2 needs the latest end per pack, so that old packs are not opened for this.

In step 2 `activity_hours.record_id` becomes nullable: it names one contributing record, which a packed day
no longer has.

## 6. Late changes

Before a batch is imported, in the same transaction and lock:

| Batch contains | Action |
|---|---|
| Only samples a pack already holds, unchanged | Skipped as repeated, no restore. A full resend after re-installing the app stays cheap |
| A new or replaced sample of a packed day | The day is restored first |
| A deletion of a packed sample id | The day is restored first. The id is looked up in one scan of the packs, only for ids with no observation; no index on ids |

Restoring reads the pack's batches with the normal importer code, inserts records and observations
in pack order with their status, and removes the pack. Import and rebuild then run as today, and
the day is packed again later. Importer changes must keep old batches readable.

## 7. Running it

- `health-assist stats pack --dry-run` reports days, samples and expected space; `stats pack`
  packs; `stats unpack --start --end` restores. Progress lines as in `stats refresh`.
- The first run is by hand, after a backup. Then a setting lets the worker pack when idle, a few
  days per run; default off.
- PostgreSQL reuses the freed space but does not shrink the files. To get the disk space back
  after the first run: `VACUUM FULL` by hand, with services stopped and free space for a copy.
- Bundles and backups carry the packs (`TABLE_ADDING_MIGRATIONS`). A bundle with packs loads only
  into a database that has the table.

## 8. Order of work

| Step | Content | Deletes data |
|---|---|---|
| 1 (done) | `wellbeing.samples()` over rows only; the readers of §5 use it; results unchanged; day chart copies dropped | no (derived copies only) |
| 2 | `sample_packs`, `stats pack`, `stats unpack`, restore in the import, bundles | only by command |
| 3 | First run on the real database, sizes compared with §1 | yes, after a backup |
| 4 | Worker setting | when switched on |

## 9. Tests

- Pack, then unpack: observations, records and links equal the originals except for their ids.
- Every read (day, week … 10 years, workout pulse, agent) is equal before and after packing.
- A full refresh, and one after a time zone change, give the same summaries packed and unpacked.
- Late new, replaced, deleted and repeated samples on a packed day give the same result as on an
  unpacked one.
- A missing or altered batch, or a differing summary, leaves the day unpacked.
- Clinical rows, Huawei export rows and the metrics "never packed" are untouched.
- Bundle round trip with packed and unpacked days.
- Ten synthetic years: agent summary and the deleted-id scan within their statement timeouts.

## 10. Open

- Synced types without a use (e.g. walking distance) are stored as records only and are not packed.
  Check how many there are; if they matter, drop their rows after 30 days, as the batch keeps them.
- Real sizes on the live database, before step 2.
