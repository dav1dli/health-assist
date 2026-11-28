# Data Bundle

A data bundle is one encrypted file that holds everything needed to stand up or restore a
Health Assist host: database contents in the baseline schema, evidence files (reviewed
source documents) and deployment secrets. It is not the clinical *documents bundle* of
[clinical.md](clinical.md) §2, which is an import source.

Code: `src/backend/health_assist/bundle/`. Test: `tests/bundle/run_bundle_test.sh`.

## 1. Purpose

| Use | Source | Command |
|---|---|---|
| Bootstrap from the legacy system | legacy database (migrations 001–034) | `export-legacy`, then `load` |
| Recovery after loss of a host | backup bundle | `load` into a fresh baseline database |
| Move to another host or the cloud | running baseline database | `export`, then `load` |
| Backup | running baseline database | `backup create` (wraps `export`: free-space preflight, retention, history in `ops.backups`; docs/deployment-local.md) |

## 2. Format (`health-assist-bundle-v1`)

An AES-256 encrypted ZIP (WinZip AES, ZIP64, deflate). Every member is encrypted,
including the manifest. Members:

| Member | Content |
|---|---|
| `manifest.json` | Format, schema, inventory and hashes. Written last, read first. |
| `tables/<schema>.<table>.csv` | PostgreSQL `COPY … (FORMAT csv, HEADER true)` in baseline column order |
| `files/<NNNNNN>` | Evidence files, numbered 000001… in manifest order; the relative path is only in the manifest |
| `secrets/<NNNNNN>` | Deployment secrets (opaque bytes), numbered the same way; the name is only in the manifest |

Manifest fields: `format` (`health-assist-bundle-v1`), `schema` (`001_baseline`),
`created_at` (UTC), `source` (`legacy-034` or `health-assist`), `subjects` (subject keys
in the bundle), `tables` (`name`, `columns`, `rows`, `member`, `sha256`, `bytes`), `files`
(`path`, `member`, `sha256`, `bytes`) and `secrets` (`name`, `member`, `sha256`, `bytes`).
Hashes and sizes are of the uncompressed member bytes. File and secret members have opaque
sequential names because ZIP member names are not encrypted.

A bundle of another schema version is refused. When the schema moves past the baseline,
the loader gains a mapping step for older bundles (as the legacy exporter does today).
Migrations that leave every carried table's columns unchanged keep the `001_baseline`
layout (`LAYOUT_COMPATIBLE_MIGRATIONS`: `002_admin_jobs`, `004_wellbeing`, `005_backups`, `006_sleep_coverage`); migrations that only remove a
carried table are handled as in §4 (`TABLE_REMOVING_MIGRATIONS`: `003_profile_without_muscle_mass`
removes `profile.muscle_mass_entries`). A unit test requires every schema file to be in one
of the two lists, so a new migration forces this decision.

## 3. Commands

Run as `PYTHONPATH=src/backend python -m health_assist.bundle <command>`. Dependencies:
Python 3.11+, `psycopg` 3 and `pyzipper`. Database options: `--dsn-env NAME` (libpq
connection string in an environment variable) or `--pg-host`, `--pg-port`, `--pg-dbname`,
`--pg-user`, `--pg-password-file`. The bundle password comes from `--password-file`.

| Command | What it does |
|---|---|
| `export-legacy` | Connects to the legacy database as `health_migrator`, checks it is at migration 034, runs the preflight checks, then streams one mapping `SELECT` per carried table ([legacy-mapping.md](legacy-mapping.md), code in `legacy_mapping.py`). The legacy subject `local` is written as `default`. Adds `--documents DIR` and the `--secret NAME…` files from `--secrets DIR`. |
| `export` | Same format from a baseline database (`source: health-assist`): plain `COPY` of every carried table plus `health.subjects` and `access.*`. |
| `verify` | Checks manifest format, schema and structure, the member set (nothing missing, nothing extra, no duplicates), that every member is encrypted, safe member paths, and the size and SHA-256 of every member. Prints counts only, never contents. |
| `load` | Verifies, then loads into a baseline database as `health_migrator` (§5). Writes files under `--files-out` and secrets under `--secrets-out`. `--target-subject` picks the subject for a single-subject bundle (default: the target's default subject). |

Exit status: 0 success, 1 bundle or data error, 2 usage error, 130/143 interrupted.

## 4. Carried vs. Rebuilt

Carried (data-model.md §9.5): `health.*` except `schema_migrations`; `intake.*`;
`assay.*`; `profile.*`; `wellbeing.activity_*`, `workout_heart_rate` and the three
activity import tables; `ops.jobs` and `ops.job_events`. A new-schema export also carries
`health.subjects` and `access.principals`/`principal_events`.

Removed tables. A table carried by the `001_baseline` layout but removed by a later
migration (`profile.muscle_mass_entries`, removed by 003):

| Case | Behaviour |
|---|---|
| `export` from a database where the table is gone | The table is omitted from the manifest (the bundle stays `001_baseline`; the progress output says so) |
| `export` from a database that still has it, `export-legacy` | The member is written as usual (legacy: the table holds no data, so it is empty) |
| `load` into a database where the table is gone, member empty | The member is skipped (reported as `empty, removed by 003_…; skipped`) |
| `load` into a database where the table is gone, member has rows | Refused before anything is written: `profile.muscle_mass_entries: the bundle carries N row(s), but the target schema removed this table (003_profile_without_muscle_mass); refusing to load` |
| `load` of a bundle without the member into a database that has the table | The table stays empty |

Any other table missing from the target is an error (schema not applied).

Rebuilt, never carried: the derived wellbeing tables (sleep, weight, blood pressure, heart
rate including resting heart rate, SpO₂ from 004). After a load they are empty; a `refresh_wellbeing` job per subject rebuilds them.
Also not carried: `schema_migrations` (the runner writes its own rows), `ops.lock_ids` (seeded
by the baseline), `ops.job_results`, `ops.backups` (005; a restored host starts its own backup
history) and database roles (created by `roles.sql`).

## 5. Load Procedure

1. Verify the whole bundle (§3).
2. In ONE transaction: apply the removed-table rule of §4; refuse unless every carried and
   access table present in the target is empty; check that each table's bundle columns equal
   the target's columns in order.
3. For each table in foreign-key order (`tables.py`): stream the member into a staging table
   created in a transient schema (`COPY … FROM STDIN (FORMAT csv, HEADER MATCH)`), checking
   size and hash on the way; then `INSERT INTO target OVERRIDING SYSTEM VALUE SELECT …`, so
   ids are preserved and every baseline constraint and trigger checks every row. Subjects
   are upserted; for a bundle without `health.subjects` the bundle subject is mapped to the
   target subject.
4. Drop the staging schema, set every identity sequence to `max(id)`, and compare each
   table's row count with the manifest.
5. Write files and secrets (mode 0600, directories 0700, `O_EXCL`: existing files are never
   overwritten), then commit.

## 6. Security Properties

- **Encryption.** WinZip AES-256 per member (with an HMAC-SHA1 authentication code) under a
  password from a file. The tools refuse an empty password file and one accessible by group
  or others. The manifest is encrypted too, so evidence file paths and secret names are
  never visible without the password. ZIP metadata is not encrypted: table names (public
  schema names), the number of files and secrets, and member sizes remain visible.
- **Integrity.** Every member has a SHA-256 in the manifest; the AES HMAC detects changes
  without the password, the manifest hash detects changes made with it. The loader checks
  hashes while streaming and inside its transaction.
- **No plaintext on disk.** Export streams `COPY` output and files directly into encrypted
  members; load streams members directly into `COPY FROM STDIN`. Only the intended outputs
  (files and secrets) are written, owner-only.
- **Consistent snapshot.** Each export reads all tables in one `REPEATABLE READ READ ONLY`
  transaction.
- **Atomic output.** The bundle is written to `<output>.partial` (`O_EXCL`, 0600) and renamed
  on success; an existing output is never overwritten.
- **No data in messages.** Output and errors name tables, counts and constraints, never row
  values (database error details are not printed).
- **Safe paths.** Member paths are relative, with no `..`, empty or dot segments, backslashes,
  drive letters or control characters. `export` refuses symlinks that leave the documents
  directory, directory symlinks and special files; hidden files are included.

## 7. Failure Behaviour

| Failure | Result |
|---|---|
| Export error, Ctrl-C, SIGTERM, SIGHUP | Partial file removed; no output |
| Legacy row violates a baseline rule | Preflight report (table, rule, row count); nothing written |
| Wrong password, tampered or truncated member, unexpected member | `verify` and `load` fail before touching the database |
| Target not empty, column mismatch, constraint violation, count mismatch | Transaction rolled back; files written by this run removed |
| Output file exists | Refused; never overwritten |
