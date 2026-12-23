# Database (PostgreSQL)

## 1. Responsibility

One PostgreSQL 17 instance holds all Health Assist data: clinical and wellbeing evidence,
derived wellbeing stats, profile, web principals, the job queue and backup history. The
component covers:

- the `postgres` Compose service and its entrypoint wrapper;
- the database logins (`src/db/roles.sql`);
- the numbered schema files (`src/db/schema/NNN_*.sql`) and the migration runner;
- the `db` CLI group;
- the schema checks in `tests/db/`.

Tables, grants and invariants are in [../reference/data-model.md](../reference/data-model.md).

## 2. Interfaces

### 2.1 Container

| Item | Value |
|---|---|
| Image | `${POSTGRES_IMAGE:-postgres:17-bookworm}` |
| Entrypoint | `containers/postgres/entrypoint.sh`, mounted read-only, then the official `docker-entrypoint.sh` |
| Database | `health` (`POSTGRES_DB`), superuser `postgres` |
| Authentication | `scram-sha-256` for TCP connections (`POSTGRES_INITDB_ARGS`) |
| Network | `database` only (internal, no internet, no published port) |
| Volume | `pgdata` → `/var/lib/postgresql/data` (Compose names it `<project>_pgdata`) |
| Health check | `pg_isready` on 127.0.0.1 every 5 s |
| Hardening | read-only root filesystem; tmpfs for `/run/health-postgres-secrets`, `/var/run/postgresql`, `/tmp`; all capabilities dropped except `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`; `no-new-privileges` |
| Limits | memory `${HEALTH_POSTGRES_MEM_LIMIT:-4g}`, 256 processes, 128 MiB shared memory, 60 s stop grace period |

The entrypoint wrapper runs as root before the official entrypoint drops privileges. For
each of `superuser`, `migrator`, `agent`, `web_read`, `web_write` and `stats_writer` it:

1. reads the Compose secret `/run/secrets/postgres_<name>_password`;
2. fails if the file is missing, unreadable or shorter than 16 characters;
3. writes it without whitespace to `/run/health-postgres-secrets/postgres_<name>_password`,
   owned by `postgres`, mode 0400.

`roles.sql` reads these copies with `pg_read_file()`. The superuser copy is
`POSTGRES_PASSWORD_FILE`. The wrapper logs no secret values.

### 2.2 Logins (`src/db/roles.sql`)

`roles.sql` creates `health_migrator`, `health_agent`, `health_web_read`,
`health_web_write` and `health_stats_writer`, sets their passwords and per-database session
settings, and restricts `CONNECT` and `CREATE` on the database. It runs:

- at the first start of an empty volume (mounted as `/docker-entrypoint-initdb.d/10-roles.sql`);
- on every bootstrap (`src/scripts/bootstrap.sh`, from `/opt/health-assist/roles.sql`), so
  changed password files take effect.

It is idempotent. Login purposes, settings and grants:
[../reference/data-model.md](../reference/data-model.md) §4.

### 2.3 Migration runner

`src/backend/health_assist/migrate.py` applies the schema files as `health_migrator`.

| Rule | Behaviour |
|---|---|
| File names | Every `*.sql` file must match `NNN_name.sql`; numbers are unique. A misnamed file is an error. |
| Order | Numeric order. One transaction per file; the file and its `health.schema_migrations` row commit together. |
| Checksums | `sha256` of the file bytes is recorded. A changed applied file, or an applied version without a file, stops the run before anything is applied. |
| Concurrency | A session advisory lock (`migrations`, id 72419301) keeps two runners apart. |
| Empty database | `001_baseline.sql` creates `health.schema_migrations`; the runner records the baseline in the same transaction. |
| Non-empty database without bookkeeping | Refused: schema `health` exists but `schema_migrations` does not. |
| Guard | The baseline raises unless it runs as `health_migrator`. |

The image copies `src/db/schema` to `/opt/health-assist/schema` and sets
`HEALTH_SCHEMA_DIR` to it. The migration files and what each adds are listed in
[../reference/data-model.md](../reference/data-model.md) §10.

Database states reported by the backend (`db.classify`):

| State | Meaning |
|---|---|
| `ok` | Newest applied version equals the newest schema file |
| `schema_outdated` | Newest applied version is older than the newest file |
| `schema_empty` | Connected, but `health.schema_migrations` is missing or empty |
| `unavailable` | Cannot connect or the login is refused |

The web app starts while the database is down and reports the state; it does not migrate.

### 2.4 `db` CLI group

Full reference: [../cli.md](../cli.md).

| Command | Login | Effect |
|---|---|---|
| `db status` | `health_migrator` | State, applied and pending files, changed checksums. Exit 1 when unavailable or a checksum differs. |
| `db migrate` | `health_migrator` | Applies pending files. Run `roles.sql` first. |
| `db check` | `health_web_read` | Read-only clinical validation (provenance, domains, time precision, hashes, deletion receipts, `exact_observations`). `--subject KEY`, `--json`. Exit 1 when a check fails. |

### 2.5 Loopback publication (`containers/compose.db-admin.yaml`)

The `database` network is internal, so PostgreSQL has no published port. The optional
overlay publishes it on `127.0.0.1:${HEALTH_POSTGRES_PORT:-55432}` for `psql` or a GUI
client. It adds a separate bridge network `db_admin`. Enable it in `.env`:

```sh
# .env, repository root
COMPOSE_FILE=containers/compose.yaml:containers/compose.db-admin.yaml
```

Bootstrap reads `COMPOSE_FILE` from `.env`, so the overlay applies there too.

## 3. Configuration

| Setting | Where | Purpose |
|---|---|---|
| `POSTGRES_IMAGE`, `HEALTH_POSTGRES_MEM_LIMIT` | `.env` | Image and memory cap. A large bundle load needs about 2 GiB or more. |
| `HEALTH_POSTGRES_PORT` | `.env` | Loopback port of the admin overlay |
| `COMPOSE_PROJECT_NAME` | `.env` | Prefix of the `pgdata` volume. Changing it makes Compose use a new, empty volume. |
| `HEALTH_PRIVATE_DIR` | `.env` | Holds `secrets/postgres_<name>_password` (created by `secrets init`) |
| `HEALTH_DB_HOST`, `HEALTH_DB_PORT`, `HEALTH_DB_NAME` | backend, [../configuration.md](../configuration.md) | Connection target; Compose sets `postgres`, `5432`, `health` |
| `HEALTH_DB_<LOGIN>_PASSWORD_FILE` | backend | One password file per login |
| `HEALTH_DB_CONNECT_TIMEOUT`, `HEALTH_DB_POOL_MAX_SIZE` | backend | Connect timeout; pool size per login in the web app |
| `HEALTH_SCHEMA_DIR` | backend | Schema files; empty means `src/db/schema` of the source tree |

Each service mounts only the password files of the logins it uses: `web` gets `web_read`
and `web_write`, `agent-api` gets `agent`, `worker` gets `stats_writer`, `intake` gets `intake_agent`,
`device-ingest` gets `device_ingest`. The `tools`
container bind-mounts `private/secrets` and can use every login.

## 4. How to Run and Test

Start the database, apply logins and migrations (bootstrap does the same):

```sh
# host, repository root
docker compose up -d --wait postgres
docker compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U postgres -d health -f /opt/health-assist/roles.sql
docker compose run --rm tools db migrate
docker compose run --rm tools db status
```

Validate clinical data:

```sh
# host, repository root
docker compose run --rm tools db check --json
```

Connect through the admin overlay (overlay enabled in `.env`):

```sh
# host
psql -h 127.0.0.1 -p 55432 -U health_web_read -d health
```

Schema tests:

```sh
# host, repository root (needs Docker; does not use Compose or the deployment volume)
bash tests/db/run_baseline_test.sh
```

The script starts a throwaway `postgres:17-bookworm` container (name
`ha-baseline-test`, override with `HEALTH_TEST_CONTAINER_PREFIX`) with database
`health_test` and dummy passwords. It then:

1. runs `roles.sql` twice (idempotency);
2. applies `001_baseline.sql` as `health_migrator` and runs `tests/db/baseline_checks.sql`;
3. applies each later file and runs its `tests/db/schema_NNN_checks.sql`;
4. checks that `003` refuses a muscle mass table that holds rows.

The checks run as the superuser, use synthetic data and roll back. The script prints
`PASS` or `FAIL` and removes the container.

Rules:
- Never edit an applied schema file; add a new numbered one with its check file and a step
  in `run_baseline_test.sh`.
- Do not delete the `pgdata` volume. Restore tests use a separately named database only.

## 5. Limits and Known Gaps

- One instance, one database. There is no replication and no point-in-time recovery;
  backups are encrypted bundles ([bundles-and-backups.md](bundles-and-backups.md)).
- Row-level security is not implemented; the backend scopes queries by subject.
- Migrations are forward-only. There is no down migration.
- The web app and agent API never migrate. An outdated schema shows as
  `schema_outdated` until an operator runs `db migrate`.
