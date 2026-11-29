# Data Bundle

A data bundle is one encrypted file that holds what is needed to stand up or restore a
Health Assist host: the database contents, the evidence files (reviewed source documents)
and the carried deployment secrets. Backups are bundles. A bundle is not the clinical
documents bundle of [clinical.md](clinical.md), which is an import source.

Code: `src/backend/health_assist/bundle/`, CLI group `bundle` (`cli/cmd_bundle.py`).
Backups and secrets: [../components/bundles-and-backups.md](../components/bundles-and-backups.md).

## 1. Uses

| Use | Source | Commands |
|---|---|---|
| Backup | running database | `backup create` (wraps `bundle export`) |
| Restore after loss of a host | backup bundle | `bundle load` into an empty database (through `src/scripts/bootstrap.sh --bundle`) |
| Move to another host | running database | `bundle export`, then `bundle load` on the new host |
| Migration from the legacy app (temporary) | legacy database | `bundle export-legacy`, then `bundle load` (§3.5) |

## 2. Format

### 2.1 Container

Format name `health-assist-bundle-v1`, schema `001_baseline`. The file is a ZIP (ZIP64,
deflate) with WinZip AES-256 encryption on every member, including the manifest.

| Member | Content |
|---|---|
| `manifest.json` | Format, schema, inventory and hashes. Written last, read first. |
| `tables/<schema>.<table>.csv` | PostgreSQL `COPY … (FORMAT csv, HEADER true, ENCODING 'UTF8')` in the table's column order |
| `files/<NNNNNN>` | Evidence files, numbered `000001`… in manifest order |
| `secrets/<NNNNNN>` | Deployment secrets (opaque bytes), numbered the same way |

ZIP member names are not encrypted. File and secret members therefore have opaque
sequential names; the relative path and the secret name exist only in the encrypted
manifest. Table member names are schema names, which are public.

### 2.2 Manifest

| Field | Content |
|---|---|
| `format` | `health-assist-bundle-v1` |
| `schema` | `001_baseline` |
| `created_at` | UTC time, ISO 8601 |
| `source` | `health-assist` (`export`) or `legacy-034` (`export-legacy`) |
| `subjects` | Subject keys in the bundle |
| `tables` | `name`, `columns`, `rows`, `member`, `sha256`, `bytes` |
| `files` | `path` (relative), `member`, `sha256`, `bytes` |
| `secrets` | `name`, `member`, `sha256`, `bytes` |

Hashes and sizes are of the uncompressed member bytes. The reader refuses unknown or
missing keys, duplicate tables, files, secrets or members, member names that do not match
the entry, unsafe paths, invalid secret names and a manifest over 64 MiB.

### 2.3 Schema versions

A bundle whose `schema` is not `001_baseline` is refused. Every schema file in
`src/db/schema/` is classified in `bundle/archive.py`:

| List | Meaning | Members |
|---|---|---|
| `LAYOUT_COMPATIBLE_MIGRATIONS` | Carried tables keep the `001_baseline` columns | `001_baseline`, `002_admin_jobs`, `004_wellbeing`, `005_backups`, `006_sleep_coverage`, `008_intake_discard` |
| `TABLE_REMOVING_MIGRATIONS` | Only removes carried tables (§4.2) | `003_profile_without_muscle_mass` (removes `profile.muscle_mass_entries`) |
| `TABLE_ADDING_MIGRATIONS` | Only adds carried tables (§4.3) | `007_intake_write` (adds `intake.uploads`, `intake.draft_requests`, `intake.events`) |

A unit test (`test_every_schema_file_is_classified_for_bundles` in
`tests/backend/test_admin_unit.py`) requires every schema file to be in exactly one list,
so a new migration forces a decision. A migration that changes a carried table's columns
needs a new bundle schema and a mapping step for older bundles. `export` refuses a
database that has an unclassified migration applied.

## 3. Commands

The commands are the `bundle` group of the CLI ([../cli.md](../cli.md)). The same commands
run as `python -m health_assist.bundle <command>` with `PYTHONPATH=src/backend`
(dependencies: Python 3.11+, `psycopg` 3, `pyzipper`).

```sh
# host, repository root
docker compose run --rm tools bundle verify --bundle /backups/<file> --password-file /secrets/backup_password
```

### 3.1 Options

| Option | Commands | Meaning |
|---|---|---|
| `--password-file FILE` | all | Bundle password (§6.1) |
| `--output FILE` | `export`, `export-legacy` | Bundle to create; never overwritten |
| `--documents DIR` | `export`, `export-legacy` | Evidence files to include (whole tree) |
| `--secrets DIR`, `--secret NAME…` | `export`, `export-legacy` | Secret files to include, by name |
| `--bundle FILE` | `verify`, `load` | Bundle to read |
| `--files-out DIR` | `load` | Where evidence files are written (required when the bundle has files) |
| `--secrets-out DIR` | `load` | Where secrets are written (required when the bundle has secrets) |
| `--target-subject KEY` | `load` | Subject for a bundle without `health.subjects` (default: the target's default subject) |
| `--dsn-env NAME` or `--pg-host`, `--pg-port`, `--pg-dbname`, `--pg-user`, `--pg-password-file` | `export`, `export-legacy`, `load` | Database connection |

For `export` and `load`, connection options not given default to the configured database
(`HEALTH_DB_HOST`, `HEALTH_DB_PORT`, `HEALTH_DB_NAME`) as `health_migrator` with
`HEALTH_DB_MIGRATOR_PASSWORD_FILE` ([../configuration.md](../configuration.md)).
`export-legacy` always needs explicit connection options. The connection string and
passwords are never printed. Each session lifts the statement and idle timeouts.

### 3.2 `bundle export`

Writes a bundle of a running database (`source: health-assist`). Checks that the applied
migrations are all bundle-compatible (§2.3), then copies every table of §4.1 plus
`health.subjects` and `access.principals`/`access.principal_events` with plain `COPY`.
A table removed by a later migration is omitted (§4.2).

### 3.3 `bundle verify`

Needs no database. Decrypts the manifest and checks its structure, the member set (nothing
missing, nothing extra, no duplicates), that every member is encrypted, and the size and
SHA-256 of every member. Prints counts only, never contents.

### 3.4 `bundle load`

Verifies the bundle, then loads it into an empty database as `health_migrator` (§5).
Prints a reminder that the derived wellbeing tables are empty (§4.3).

### 3.5 `bundle export-legacy`

Exists only for the one-time migration from the legacy app. It connects to the legacy
database, checks that it is at migration `034_*`, runs preflight checks for rows that
would break a baseline rule, then streams one mapping `SELECT` per carried table
(`bundle/legacy_mapping.py`). The legacy subject `local` is written as `default`. The
result is a normal `001_baseline` bundle (`source: legacy-034`). Runbook:
[../migration/README.md](../migration/README.md); table mapping:
[../migration/legacy-mapping.md](../migration/legacy-mapping.md). Both documents are
temporary and go away with the legacy app.

### 3.6 Exit status

| Status | Meaning |
|---|---|
| 0 | Success |
| 1 | Bundle, data or database error |
| 2 | Usage error |
| 130 | Interrupted (Ctrl-C) |
| 143 | Terminated (SIGTERM, SIGHUP) |

## 4. Carried and Rebuilt Data

### 4.1 Carried

The table list and load order are in `bundle/tables.py` (parents before children).

| Schema | Tables |
|---|---|
| `health` | `subjects` (export only), `import_runs`, `source_files`, `source_records`, `observations`, `observation_sources`, `quality_issues`, `documents`, `accepted_intakes`, `medication_orders`, `pharmacy_sales`, `pharmacy_items`, `intake_laboratory_results`, `document_deletions` |
| `intake` | `documents`, `proposals`, `decisions`, `review_cards`, `review_intents` |
| `assay` | `mapping_versions`, `mapping_decisions`, `mapping_revocations`, `result_applications`, `application_revocations` |
| `profile` | `entries`, `muscle_mass_entries` (§4.2), `activity_goal_entries` |
| `wellbeing` | `activity_sources`, `activity_days`, `activity_day_evidence`, `activity_hours`, `activity_hour_evidence`, `activity_workouts`, `activity_workout_evidence`, `workout_heart_rate`, `activity_imports`, `activity_hour_imports`, `workout_heart_rate_imports` |
| `ops` | `jobs`, `job_events` |
| `access` | `principals`, `principal_events` (export only) |

Evidence files come from `--documents` (`backup create` uses `HEALTH_DOCUMENTS_DIR`).
Secrets are the files named by `--secret`; `backup create` carries the set listed in
[../components/bundles-and-backups.md](../components/bundles-and-backups.md) §2.3.

### 4.2 Removed tables

`profile.muscle_mass_entries` is part of the `001_baseline` layout but removed by
`003_profile_without_muscle_mass`.

| Case | Behaviour |
|---|---|
| `export` from a database without the table | Omitted from the manifest; the progress output says so |
| `export` from a database with the table, `export-legacy` | Written as usual |
| `load` into a database without the table, member empty | Skipped (`empty, removed by 003_…; skipped`) |
| `load` into a database without the table, member has rows | Refused before anything is written |
| `load` of a bundle without the member into a database with the table | Table stays empty |

Any other table missing from the target is an error (schema not applied).

### 4.3 Added tables

`intake.uploads`, `intake.draft_requests` and `intake.events` are carried tables added by
`007_intake_write` (`tables.ADDED_TABLES`). Bundles stay `001_baseline` bundles.

| Case | Behaviour |
|---|---|
| `export` from a database with the tables | Written as usual |
| `export` from a database before `007` | Omitted from the manifest; the progress output says so |
| `export-legacy` | Never written (the legacy database has no such tables) |
| `load` of a bundle without the members | Tables stay empty |
| `load` into a database before `007`, member empty | Skipped (`empty, added by 007_…, not applied in the target; skipped`) |
| `load` into a database before `007`, member has rows | Refused before anything is written: migrate the target first |

### 4.3 Never carried

| Data | Why / how it comes back |
|---|---|
| Derived wellbeing tables: `sleep_*`, `weight_*`, `bp_measurements`, `heart_rate_*`, `resting_heart_rate_days`, `spo2_*` | Rebuilt from carried evidence: `stats refresh` or a `refresh_wellbeing` job per subject. Bootstrap runs `stats refresh` for every subject after a load. |
| `health.schema_migrations` | The migration runner writes its own rows |
| `ops.lock_ids` | Seeded by the schema files |
| `ops.job_results` | Job results stay with the host that ran them |
| `ops.backups` | A restored host starts its own backup history |
| Database roles and passwords | Created by `src/db/roles.sql` and `secrets init` on each host |

## 5. Load Procedure

1. Verify the whole bundle (§3.3). Refuse tables this tool does not load.
2. Check every output path before any database work. A file that already exists with
   identical size and SHA-256 is kept and skipped, so re-running a load is harmless. Any
   other existing file (or symlink) stops the load.
3. In one transaction: apply §4.2; refuse unless every carried and access table in the
   target is empty; create the staging schema `bundle_load_stage`; check that each
   table's bundle columns equal the target columns in order; map the subject (step 5).
4. For each table in load order: stream the member into a staging table
   (`COPY … FROM STDIN (FORMAT csv, HEADER MATCH)`), checking size and hash on the way,
   and compare its row count with the manifest. Then
   `INSERT INTO target OVERRIDING SYSTEM VALUE SELECT …`: ids are preserved and every
   constraint and trigger checks every row.
5. Subjects. A bundle with `health.subjects` keeps its subject keys: rows are upserted and
   the bundle must have exactly one default subject (`--target-subject` is refused). A
   bundle without it has at most one subject, mapped to `--target-subject` or the
   target's default subject.
6. Drop the staging schema, set every identity sequence to `max(id)`, compare each table's
   row count with the manifest (`health.subjects`: at least the manifest count).
7. Write files and secrets (files 0600, new directories 0700, `O_EXCL`, `O_NOFOLLOW`,
   fsync), then commit.

The staging tables live in a real schema because `health_migrator` has `CREATE` on the
database but no `TEMPORARY` privilege. The schema is dropped inside the transaction, so a
failed load leaves nothing behind.

## 6. Security Properties

### 6.1 Encryption and password

WinZip AES-256 per member with an HMAC-SHA1 authentication code. The password is read from
a regular file; the tools refuse an empty file and one accessible by group or others. One
trailing newline is ignored. The manifest is encrypted, so evidence paths and secret names
are not visible without the password. ZIP metadata is not encrypted: table names, the
number of files and secrets, and member sizes remain visible.

### 6.2 Integrity

Every member has a SHA-256 in the manifest. The AES HMAC detects changes made without the
password; the manifest hash detects changes made with it. The loader checks hashes while
streaming, inside its transaction.

### 6.3 No plaintext on disk

Export streams `COPY` output and files straight into encrypted members. Load streams
members straight into `COPY FROM STDIN`. Only the intended outputs (files, secrets) are
written, owner-only.

### 6.4 Consistent snapshot

Each export reads all tables in one `REPEATABLE READ READ ONLY` transaction.

### 6.5 Atomic output

The bundle is written to `<output>.partial` (`O_EXCL`, 0600), fsynced and renamed on
success. An existing output is never overwritten. A leftover `.partial` file blocks the
next export until it is removed.

### 6.6 No data in messages

Output and errors name tables, columns, constraints and counts, never row values. Database
error details and context are not printed; data-exception messages are cut before the
quoted value.

### 6.7 Safe paths

Member paths must be relative, with no `..`, empty or dot segments, backslashes, drive
letters or control characters. Secret names match `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}`.
`export` includes hidden files, follows a file symlink only when it stays inside the
documents directory, and refuses directory symlinks and special files. `load` refuses an
output path that would resolve outside `--files-out` or `--secrets-out`.

## 7. Failure Behaviour

| Failure | Result |
|---|---|
| Export error, Ctrl-C, SIGTERM, SIGHUP | Partial file removed; no output |
| Database has an unclassified migration (`export`) | Refused before writing |
| Legacy row violates a baseline rule (`export-legacy`) | Preflight report (table, rule, row count); nothing written |
| Wrong password, tampered, truncated, missing or extra member | `verify` and `load` fail before touching the database |
| Output file exists with different content (`load`) | Refused before any database work |
| Target not empty, column mismatch, constraint violation, count mismatch | Transaction rolled back; files and directories written by this run removed |
| Output bundle exists (`export`) | Refused; never overwritten |

## 8. Limits and Known Gaps

- Only one bundle schema (`001_baseline`) exists; there is no mapping step for older
  bundle schemas yet.
- Load needs an empty target; there is no merge or incremental load.
- ZIP metadata (table names, member counts and sizes) is visible without the password.
- The Hermes home is not part of a bundle ([../deployment-local.md](../deployment-local.md)).
