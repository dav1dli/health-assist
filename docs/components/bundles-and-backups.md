# Bundles and Backups

## 1. Responsibility

This component moves a whole Health Assist installation in and out of one encrypted file
and manages the deployment secret files.

| Part | Code | Does |
|---|---|---|
| Bundle tooling | `src/backend/health_assist/bundle/`, `cli/cmd_bundle.py` | `bundle export`, `verify`, `load`, `export-legacy` ([../reference/bundle.md](../reference/bundle.md)) |
| Backups | `src/backend/health_assist/backup.py`, `cli/cmd_backup.py` | `backup create` (bundle export with lock, free-space check, retention, history), `backup list` |
| Deployment secrets | `src/backend/health_assist/deploy_secrets.py`, `cli/cmd_secrets.py` | `secrets init` (adopt and generate), `secrets status` |

Restore is `bundle load` into an empty database. There is no in-place restore over
existing data.

## 2. Interfaces

### 2.1 Commands

All commands run in the `tools` container (entrypoint `health-assist`). Full options:
[../cli.md](../cli.md).

| Command | Login | Does |
|---|---|---|
| `backup create` | `health_migrator` | Writes `health-assist-backup-<UTC timestamp>.bundle` to `HEALTH_BACKUP_DIR`, applies retention, records the attempt. Options `--keep N`, `--min-free-mb MIB`, `--no-documents`, `--no-secrets`, `--quiet` (progress lines, one per table, go to stderr by default). |
| `backup list` | `health_web_read` | Recorded backups, newest first, with whether each file is still on disk. `--limit N`, `--json`. |
| `secrets init` | none | Creates the missing secret files in `HEALTH_SECRETS_DIR`; never overwrites. |
| `secrets status` | none | Lists every secret file: present (with mode, flags "too open") or missing. Exit 1 when a required one is missing. |
| `bundle export`, `bundle verify`, `bundle load`, `bundle export-legacy` | see [../reference/bundle.md](../reference/bundle.md) §3 | |

### 2.2 `backup create` steps

1. Read the backup password from `HEALTH_BACKUP_PASSWORD_FILE` (regular file, not
   accessible by group or others, not empty).
2. Take the advisory lock `ops.lock_id('backup')`. A second concurrent backup is refused
   ("another backup is running").
3. Free-space check on `HEALTH_BACKUP_DIR`: free space must be at least
   `max(3 × last backup size, HEALTH_BACKUP_MIN_FREE_MB)`. The last size is the latest
   successful row in `ops.backups`, else the largest backup file present. A refusal is
   recorded as `insufficient_space`.
4. Run the bundle exporter into `health-assist-backup-<YYYYMMDDTHHMMSSZ>.bundle`. A name
   that already exists is bumped by one second; nothing is overwritten. Contents: every
   carried table, the evidence files under `HEALTH_DOCUMENTS_DIR` (unless
   `--no-documents` or the directory is missing), the carried secrets (unless
   `--no-secrets`).
5. Only after success: delete the oldest `health-assist-backup-*.bundle` files beyond
   `--keep` (default `HEALTH_BACKUP_KEEP`). Retention never touches other files,
   symlinks or the new backup.
6. Record the attempt in `ops.backups`.

A failed export records `export_failed`; Ctrl-C or SIGTERM records `interrupted`. The
partial file is always removed. If the backup is written but the history row cannot be
inserted, the command exits 1 and says so.

### 2.3 Carried secrets

`deploy_secrets.CARRIED` lists the secrets a backup includes and `secrets init
--adopt-from` takes back:

| Carried | Not carried (each host generates its own) |
|---|---|
| `tls.crt`, `tls.key`, `local_admin.htpasswd`, `medical_api_token`, `oauth2_client_secret`, `oauth2_cookie_secret`, `oauth2_allowed_emails` | the six `postgres_*_password` files, `health_proxy_token`, `health_local_proxy_token`, `backup_password` |

Adoption also accepts the legacy file names and unwraps a legacy JSON agent token.

### 2.4 `secrets init`

1. Adopt: with `--adopt-from DIR`, copy carried secrets that are missing.
2. Generate what is still missing: random database passwords, proxy tokens, agent token
   and backup password; the oauth2-proxy cookie secret; a self-signed TLS pair for
   `--hosts` (ECDSA P-256, 825 days); the local-admin htpasswd (SHA-512 crypt) from
   `--admin-password-stdin` or `--admin-password-file`.
3. `--only NAMES` restricts generation (bootstrap uses it for the database passwords
   before PostgreSQL first starts).

Files are created 0600 with `O_EXCL`; the directory 0700. Values are never printed.
`oauth2_client_secret` and `oauth2_allowed_emails` come from the operator (Google sign-in
only).

### 2.5 Tables

| Table | Written by | Read by |
|---|---|---|
| `ops.backups` (migration `005_backups`) | `backup create` (`health_migrator`) | `backup list`, Admin › Operations (`health_web_read`) |

One row per attempt: `started_at`, `finished_at`, `result` (`succeeded`, `failed`),
`file_name`, `size_bytes`, `sha256` of the encrypted file, `error_code`
(`insufficient_space`, `export_failed`, `interrupted`), `kept`, `deleted`, `recorded_by`
(`local:<OS user>`). Metadata only. `ops.backups` is not carried in bundles.

Admin › Operations (`GET /api/admin/system-status`, `operations.backup_status`) shows
`ok` (latest attempt succeeded), `failed` (latest attempt failed; the last good backup is
still shown) or `never`.

## 3. Configuration

Settings ([../configuration.md](../configuration.md)): `HEALTH_BACKUP_DIR`,
`HEALTH_BACKUP_PASSWORD_FILE`, `HEALTH_BACKUP_KEEP`, `HEALTH_BACKUP_MIN_FREE_MB`,
`HEALTH_SECRETS_DIR`, `HEALTH_DOCUMENTS_DIR`, `HEALTH_DB_MIGRATOR_PASSWORD_FILE`.

The `tools` service in `containers/compose.yaml` (profile `tools`) uses bind mounts
instead of Compose secrets, because `secrets init` creates the files and `bundle load` and
`backup create` write to the private directories:

| Host path | Container path | Setting |
|---|---|---|
| `${HEALTH_PRIVATE_DIR}/secrets` (`private/secrets`) | `/secrets` | `HEALTH_SECRETS_DIR=/secrets`, `HEALTH_BACKUP_PASSWORD_FILE=/secrets/backup_password`, `HEALTH_DB_*_PASSWORD_FILE=/secrets/postgres_*_password` |
| `${HEALTH_PRIVATE_DIR}/documents` | `/documents` | `HEALTH_DOCUMENTS_DIR=/documents` |
| `${HEALTH_PRIVATE_DIR}/backups` | `/backups` | `HEALTH_BACKUP_DIR=/backups` |

`HEALTH_BACKUP_KEEP` (default 7) and `HEALTH_BACKUP_MIN_FREE_MB` (default 1024) pass
through from `.env`. The container runs as `HEALTH_UID:HEALTH_GID`, the owner of
`private/`, so the files stay 0600 on the host. `src/scripts/bootstrap.sh` creates the
three directories with mode 0700.

## 4. How to Run and Test It

### 4.1 Backups

```sh
# host, repository root
docker compose run --rm tools backup create
docker compose run --rm tools backup list
docker compose run --rm tools bundle verify --bundle /backups/<file> --password-file /secrets/backup_password
```

Nightly from the host crontab (`crontab -e`; adjust the path):

```cron
# host crontab
30 2 * * * cd /path/to/health-assist && docker compose run --rm -T tools backup create >> private/backups/backup.log 2>&1
```

Keep a copy of the backups and of `private/secrets/backup_password` off the host,
separately. Without the password a backup cannot be restored.

### 4.2 Restore

```sh
# host, repository root of a fresh checkout (or a second Compose project)
bash src/scripts/bootstrap.sh --bundle private/backups/<file>.bundle --password-file <password file>
```

Bootstrap loads the bundle only into an empty database. It writes the documents to
`private/documents` and the carried secrets to a staging directory under
`private/secrets`, runs `stats refresh` for every subject, adopts the carried secrets with
`secrets init --adopt-from`, generates the rest and removes the staging directory. The
bundle password becomes `backup_password` when there is none yet. Restoring next to a
running installation: see the backup and restore section of
[../deployment-local.md](../deployment-local.md).

### 4.3 Secrets

```sh
# host, repository root
docker compose run --rm tools secrets status
docker compose run --rm tools secrets init --hosts health.example.lan,localhost,127.0.0.1
```

### 4.4 Tests

```sh
# host, repository root
bash tests/bundle/run_bundle_test.sh
bash tests/backend/run_backend_tests.sh -k 'backup or bundle or secrets'   # pytest args; default: all backend tests
bash tests/deploy/run_deploy_test.sh
```

| Test | Covers |
|---|---|
| `tests/bundle/run_bundle_test.sh` | Throwaway containers: legacy export (skipped when the legacy migrations are not found; set `LEGACY_DB_DIR`), verify, load, backup round trip with table-by-table comparison, opaque member names, removed-table rules, negative cases (wrong password, tampering, non-empty target, unsafe password file, escaping symlink, existing output) |
| `tests/backend/test_bundle_outputs.py` | Load output planning: identical files kept, different files and symlinks refused, missing output directory refused |
| `tests/backend/test_backup_db.py` | Free-space refusal, retention, `ops.backups` rows, status in Admin › Operations, unsafe password file, schema without `ops.backups` |
| `tests/backend/test_deploy_secrets.py` | `secrets init`/`status`: generation, idempotence, adoption with legacy names, never overwriting |
| `tests/backend/test_admin_unit.py` | Every schema file is classified for bundles |
| `tests/deploy/run_deploy_test.sh` | Real image and Compose: backups with retention, Admin › Operations, restore of a second project from the newest backup |

## 5. Limits and Known Gaps

- Backups are scheduled by the host (cron); the application has no scheduler.
- Backups stay on the host; copying them off the host is manual.
- `backup_password` is not inside the backup; it must be kept separately.
- The Hermes home is not part of a backup.
- Restore needs an empty database; there is no point-in-time or partial restore.
- A carried TLS certificate does not match a host with another name; replace it with
  `secrets init --hosts …` after deleting `tls.crt` and `tls.key`.
