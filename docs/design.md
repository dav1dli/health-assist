# System Design

Health Assist is a self-hosted health record for one household. This document describes how
the system is built, how its parts talk to each other, how it is secured and how it is
operated. Component details and exact rules are linked from the
[documentation map](#8-documentation-map).

## 1. Purpose and principles

Health Assist keeps two kinds of evidence for one or more people (subjects): clinical
documents with their lab results, and wellbeing data from wearables, scales and phones. It
stores both in PostgreSQL, shows them in a web app with dashboards, and lets a Hermes chat
agent query them through a bounded, read-only interface.

| Principle | Rule |
|---|---|
| Subjects | Every record belongs to a subject. A default subject is created by the baseline migration and is used whenever none is chosen. One person uses the app today; every design decision must still work for several subjects and users, in the backend and the web app. |
| Evidence, not diagnosis | Values are stored as reported, with provenance, units, qualifiers (`<`, `>`) and reference ranges. Normalization never turns an estimate, comment or patient report into a measured clinical value. |
| Two domains | Every observation is `clinical` or `wellbeing`. The domains are read through separate functions, endpoints and agent tools and are never pooled. Device data is not treated as clinically equivalent. |
| Strict clinical | Clinical evidence is never guessed: a missing time zone, date-only precision or an unverified unit stays as recorded. |
| Pragmatic wellbeing | Derived wellbeing views apply documented defaults (metric units, the subject's home time zone, deterministic tie-breaks). Raw values, raw units and flags are always kept, and every applied default is marked. |
| Private data | Code, schema, synthetic fixtures and docs are public. Real documents, database contents, secrets, backups and agent state live only in the git-ignored `private/` directory, in Docker volumes and in password-protected bundles. |

## 2. Components

| Component | Source | Runs as (Compose service) | Details |
|---|---|---|---|
| PostgreSQL | `src/db/` (logins, numbered schema files), `containers/postgres/` | `postgres` | [components/database.md](components/database.md) |
| Web backend | `src/backend/health_assist/web/` | `web` (`health-assist web serve`) | [components/web-backend.md](components/web-backend.md) |
| Web UI | `src/web/` (React, built into the image) | served by `web` | [components/web-ui.md](components/web-ui.md) |
| Agent API | `src/backend/health_assist/agent_api/` | `agent-api` (`health-assist agent serve`) | [components/agent-api.md](components/agent-api.md) |
| Intake service | `src/backend/health_assist/intake_service/` | `intake` (`health-assist intake serve`) | [components/intake-service.md](components/intake-service.md) |
| Device ingest | `src/backend/health_assist/device_sync/` | `device-ingest` (profile `device-sync`, `health-assist device-sync serve`) | [components/device-ingest.md](components/device-ingest.md) |
| Job worker | `src/backend/health_assist/jobs.py` | `worker` (`health-assist jobs worker`) | [components/worker-and-jobs.md](components/worker-and-jobs.md) |
| Proxy and sign-in | `containers/nginx/`, oauth2-proxy | `proxy`, `oauth2-proxy` (profile `google`) | [components/proxy-and-sign-in.md](components/proxy-and-sign-in.md) |
| CLI, bundles, backups | `src/backend/health_assist/{cli,bundle}/`, `backup.py` | `tools` (profile `tools`, one-off runs) | [components/bundles-and-backups.md](components/bundles-and-backups.md), [cli.md](cli.md) |
| Hermes agent | `agent/` (policy, skills, registration) | `hermes` (profile `agent`), `hermes-register` (profile `agent-setup`) | [components/hermes.md](components/hermes.md) |
| Bootstrap | `src/scripts/bootstrap.sh` | host script | [deployment-local.md](deployment-local.md) |

`web`, `agent-api`, `intake`, `worker`, `tools` and `hermes-register` use the same image
(`containers/Dockerfile`): the Python package `health_assist` plus the built web UI. Every
backend setting is an environment variable, listed in [configuration.md](configuration.md).

## 3. Communication paths

```text
                         ingress network (published ports)
 Browser ──HTTPS :8443──► proxy (nginx) main listener ──auth_request──► oauth2-proxy ──► Google
         ──HTTPS :9443──► proxy (nginx) local-admin listener (Basic Auth, CIDR allowlist)
 Phone (PulsHealth, over Tailscale)
         ──HTTPS :8445──► proxy (nginx) device-sync listener ──► device-ingest (bearer token per phone)
                               │
                               │ proxy network (internal): HTTP, proxy token, identity headers
                               ▼
                         web (FastAPI API + built UI)
                               │
                               │ database network (internal)
                               ▼
 worker ─────────────────► PostgreSQL ◄─────────────── tools (operator CLI, one-off)
                               ▲
                               │ database network
               agent-api (REST + MCP, read-only)   intake (MCP, drafting only)
                               ▲                          ▲
                               │ agent network (internal): bearer tokens
 Telegram ◄──model_egress── hermes ──model_egress──► LLM provider
```

| From | To | Protocol | Authentication | Database login |
|---|---|---|---|---|
| Browser | proxy main listener (`8443`) | HTTPS | Google account through oauth2-proxy (`HEALTH_GOOGLE_SIGNIN=on`); otherwise 503 | — |
| Browser | proxy local-admin listener (`9443`) | HTTPS | Basic Auth (`local_admin.htpasswd`) and client CIDR allowlist | — |
| proxy | oauth2-proxy (`4180`) | HTTP `auth_request` | session cookie `__Host-health_session` | — |
| oauth2-proxy | Google | HTTPS (OIDC with PKCE) | OAuth client id and secret | — |
| proxy | web (`8600`) | HTTP | per-listener proxy token (`X-Health-Proxy-Token`); identity headers set by nginx | — |
| web | PostgreSQL (`5432`) | PostgreSQL | password (SCRAM) | `health_web_read` (reads, principal lookup), `health_web_write` (writes) |
| hermes | agent-api (`8000`) | HTTP: REST and MCP (`/mcp`) | bearer token (`medical_api_token`) | — |
| agent-api | PostgreSQL | PostgreSQL | password | `health_agent` (read-only) |
| hermes | intake (`8001`) | HTTP: MCP (`/mcp`), REST `/v1/pending` | bearer token (`medical_intake_token`) | — |
| intake | PostgreSQL | PostgreSQL | password | `health_intake_agent` (drafting only) |
| Phone (PulsHealth) | proxy device-sync listener (`8445`, `HEALTH_DEVICE_SYNC=on`) | HTTPS (Puls Sync Protocol v1) | bearer token per paired phone (SHA-256 stored) and client CIDR allowlist | — |
| proxy | device-ingest (`8450`) | HTTP | the phone's bearer token, passed through | — |
| device-ingest | PostgreSQL | PostgreSQL | password | `health_device_ingest` (authenticate, store batches) |
| worker | PostgreSQL | PostgreSQL | password | `health_stats_writer` |
| tools (CLI) | PostgreSQL | PostgreSQL | password | per command: `health_migrator`, `health_web_read`, `health_web_write`, `health_stats_writer` |
| tools (`agent smoke`) | agent-api | HTTP | bearer token | — |
| hermes | LLM provider, Telegram | HTTPS | keys stored in the Hermes home volume | — |
| Operator client | PostgreSQL on `127.0.0.1:55432` | PostgreSQL | password | any; only with the overlay `containers/compose.db-admin.yaml` |

Networks:

| Network | Members | Internet |
|---|---|---|
| `database` (internal) | postgres, web, agent-api, intake, device-ingest, worker, tools | none |
| `proxy` (internal) | proxy, web, oauth2-proxy, device-ingest | none |
| `agent` (internal) | hermes, agent-api, intake | none |
| `ingress` | proxy, oauth2-proxy | published proxy ports; oauth2-proxy reaches Google |
| `model_egress` | hermes | outbound to the LLM provider and Telegram |
| `db_admin` (overlay only) | postgres | port published on the host loopback |

Only the proxy publishes ports by default. The Hermes dashboard is published on
`127.0.0.1:19119` when Hermes runs. PostgreSQL is published only with the admin overlay,
and only on the host loopback. The web backend and the agent API are never published.

## 4. Data model overview

| Schema | Holds | Kind |
|---|---|---|
| `health` | subjects, import runs, source files, source records, observations and their sources, quality issues, documents, document deletions, schema migrations | primary |
| `intake` | uploads, extracted documents, transcriptions, draft requests, proposals, decisions, review records and an intake audit; written only through `intake.*` functions | primary |
| `assay` | reviewed assay mapping versions, decisions, applications and revocations | primary |
| `wellbeing` | activity sources, days, hours, workouts, workout heart rate (primary); per-metric daily stats and samples for sleep, weight, blood pressure, heart rate, SpO₂ (derived) | primary and derived |
| `profile` | per-subject profile entries, activity goals | primary |
| `access` | principals (Google accounts with role and subject) and their change events; Telegram users linked for intake | primary |
| `device_sync` | phone sync settings, paired connections (token hashes), their events, received batches stored verbatim, their import state and the days still to rebuild | primary |
| `ops` | jobs, job events, job results, backup history, advisory lock ids | operational |

Rules that hold across schemas:

- **Subjects.** Every subject-owned row carries a subject key. The subject also holds its
  home time zone. `user` and `reader` principals are bound to one subject; `admin`
  principals to none (all subjects).
- **Evidence domains.** `health.observations` has an `evidence_domain` of `clinical` or `wellbeing`.
  Clinical and wellbeing reads use separate functions and endpoints.
- **Primary vs derived.** Primary data comes from sources and is carried in bundles. Derived
  data (wellbeing daily stats and samples) is rebuilt from primary data by the refresh job
  and is never carried. Each derived row records the method version that produced it.
- **Provenance.** Observations link to source records and source files with SHA-256 hashes.
  Raw values, raw units, qualifiers, reference ranges, quality flags and time precision are
  kept next to normalized values.
- **Migrations.** Numbered files `src/db/schema/NNN_<name>.sql`, applied in order and
  recorded with a checksum; a changed applied file is refused.

Tables, constraints and logins: [reference/data-model.md](reference/data-model.md). Domain
rules: [reference/clinical.md](reference/clinical.md), [reference/wellbeing.md](reference/wellbeing.md).

## 5. Security

### 5.1 Identity and roles

Nginx authenticates; the backend authorizes.

- Google accounts sign in through oauth2-proxy on the main listener. Its allowlist file
  (`oauth2_allowed_emails`) is the outer gate.
- The local administrator signs in with Basic Auth on the local-admin listener. It binds to
  `127.0.0.1` by default (or a LAN address) and has a client CIDR allowlist.
- Without Google sign-in the main listener answers 503 and never proxies. There is no
  unauthenticated way in.
- Nginx always overwrites the identity and authentication-method headers and sends a
  per-listener proxy token. The backend accepts a `local` identity only with the
  local-listener token. Clients cannot supply these headers.
- The backend maps the identity to a role and a subject through `access.principals`. An
  identity without a principal gets "no access". The local administrator is always `admin`.
  A Google account becomes `admin` only by an explicit principal.
- Every API route declares its requirement (`public`, `identified`, `reader`, `user` or
  `admin`); the app refuses to start with a route that has none. Hiding menu items in the UI
  is cosmetic only.

| Role | Can use |
|---|---|
| `admin` | Everything, for every subject (subject switcher), including the Admin menu |
| `user` | App usage for their own subject; can edit its profile, goals and body measurements |
| `reader` | App usage for their own subject, view only |

Routes per role: [reference/web-app.md](reference/web-app.md).

### 5.2 Database logins and least privilege

| Login | Used by | Session |
|---|---|---|
| `health_migrator` | `db migrate`, bundle load and export, `db status` | owns every object; 120 s statement timeout |
| `health_web_read` | web reads and principal lookup; CLI `list` commands | read-only (`default_transaction_read_only`), 15 s |
| `health_web_write` | web writes through SQL functions; CLI subject and access changes | 30 s |
| `health_agent` | agent API | read-only, 15 s |
| `health_stats_writer` | job worker and stats refresh | 120 s |
| `health_intake_agent` | intake service: claims draft requests, writes transcriptions and proposals for its claims; cannot decide or file | 30 s |
| `health_device_ingest` | device ingest: checks a phone's token, stores its batches; reads nothing | 30 s |
| `postgres` (superuser) | the `postgres` container; bootstrap applying `roles.sql` | not used by any app service |

`src/db/roles.sql` creates the logins with `NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
NOBYPASSRLS` and a connection limit of 20. Read-only logins also ask for read-only sessions
on the client side. Each service mounts only the password files of the logins it uses.
Grants per table: [reference/data-model.md](reference/data-model.md).

### 5.3 Secrets

- Every secret is one file under `private/secrets/` (mode 0600, directory 0700). Services get
  them as Compose secrets, each only the ones it needs. The `tools` container bind-mounts
  the directory because `secrets init` creates the files.
- Settings name secret files (`*_FILE`). Environment variables such as
  `HEALTH_*_PASSWORD` or `HEALTH_*_TOKEN` are refused at startup. No command prints a secret.
- Bootstrap generates missing secrets and never overwrites an existing file. A bundle
  restores the carried ones (TLS pair, local-admin htpasswd, agent token, Google sign-in
  files); database passwords and proxy tokens are always new.
- Hermes provider keys and the Telegram bot token live only in the Hermes home volume.

Secret files and their users: [deployment-local.md](deployment-local.md) §4.

### 5.4 Network separation and container hardening

- `database`, `proxy` and `agent` are internal networks without internet access. Hermes
  reaches the outside only through `model_egress`; `hermes-register` has no network.
- App containers and the proxy run as the host user that owns `private/`, with a read-only
  root file system, all capabilities dropped, `no-new-privileges`, and memory, CPU and
  process limits.
- The backend accepts only allowed `Host` and `Origin` headers, limits request rates per
  identity and the size of write bodies ([configuration.md](configuration.md)).

### 5.5 Data handling

| Rule | How |
|---|---|
| Nothing private enters git | `private/`, `.env`, dumps, archives and PDFs are git-ignored; tests use synthetic data only |
| Nothing private enters the image | `.dockerignore` sends only `src/backend`, `src/db` and `src/web` |
| Bundles and backups are encrypted | AES-256 encrypted ZIP with a manifest of SHA-256 hashes; written and read as streams, never as a plaintext copy on disk ([reference/bundle.md](reference/bundle.md)) |
| Originals are served only if intact | a document original is served only when its relative path and SHA-256 match `health.source_files` |
| Logs carry no data | uvicorn access logs are off; nginx logs only failed responses as `proxy status=…`; oauth2-proxy request and auth logging are off; job results hold counts and check outcomes, never row contents; unexpected failures log the exception type only |
| Changes are audited | writes record an actor: `google:<email>` or `local:<name>` from the web, `local:<os user>` from the CLI, `worker:<host>` from the worker |

## 6. Operation

Commands run on the host from the repository root. The CLI runs as
`docker compose run --rm tools <command>` ([cli.md](cli.md)). Full procedures:
[deployment-local.md](deployment-local.md).

### 6.1 Bootstrap

`bash src/scripts/bootstrap.sh` takes a fresh checkout to running services and is safe to run
again. It:

1. creates `.env` (with the host user's uid and gid) and the private directories;
2. builds the image;
3. generates the database passwords, starts PostgreSQL, applies `roles.sql` and the
   migrations;
4. with `--bundle`: loads it into the empty database, writes its documents and secrets, and
   rebuilds the derived wellbeing stats of every subject (a database holding data is left
   alone);
5. creates the remaining secrets;
6. optionally grants Google accounts (`--grant EMAIL:ROLE[:SUBJECT]`) and starts `web`,
   `agent-api`, `intake`, `worker` and `proxy` (and `oauth2-proxy` with the `google` profile).

### 6.2 Update and migrate

```sh
# host, repository root (take a backup first)
git pull
docker compose build
docker compose stop worker
docker compose run --rm tools db migrate
docker compose up -d
```

`db migrate` applies new schema files in order as `health_migrator`.

### 6.3 Jobs and worker

Admins request jobs in Admin › Data and Admin › Operations, or with `jobs request`. Jobs are
rows in `ops.jobs`. One worker at a time (advisory lock) runs them in order as
`health_stats_writer`.

| Job kind | Does |
|---|---|
| `database_check` | connectivity, database state and row counts |
| `validate_clinical` | structural checks of the clinical evidence |
| `refresh_wellbeing` | rebuilds derived wellbeing stats for one subject (metric and range optional) |
| `intake_extract` | extracts the page text of received intake uploads (queued by uploads, not requestable) |

Details: [components/worker-and-jobs.md](components/worker-and-jobs.md).

### 6.4 Backup and restore

`backup create` writes an encrypted bundle to `private/backups/`. It first checks free space
(`HEALTH_BACKUP_MIN_FREE_MB` and three times the last backup), deletes backups beyond
`HEALTH_BACKUP_KEEP` only after a successful new one, and records every attempt in
`ops.backups`. Restore is `bundle load` into an empty database, normally through bootstrap
with `--bundle`; it never overwrites a database that holds data. The Hermes home volume is
not part of a bundle. Details: [components/bundles-and-backups.md](components/bundles-and-backups.md).

### 6.5 Monitoring

| Check | Where | Shows |
|---|---|---|
| `GET /api/healthz` | web; container health check | the process answers; never touches the database |
| `GET /api/status` | web; any identified caller | database state and schema version |
| `GET /api/admin/system-status` | web; admin | database state, server and schema version, migrations, active jobs, worker running, last backup |
| `GET /healthz` | agent-api; container health check | the process answers |
| Admin › Operations | web UI; admin | system status, job history with events, job requests |
| `db status`, `db check`, `stats status`, `secrets status`, `backup list`, `agent smoke` | CLI | [cli.md](cli.md) |

### 6.6 Failure behaviour

| Situation | Behaviour |
|---|---|
| Database unreachable | `web` and `agent-api` start anyway; their pools connect on first use. The UI shows only "Database unavailable" and retries. API calls answer 503 `database_unavailable`; only the local admin still has a role. The worker waits `HEALTH_WORKER_POLL_SECONDS` and retries. |
| Schema empty (`schema_empty`) | The UI shows empty states. Admins see a notice to run `health-assist db migrate`. |
| Schema older than the app (`schema_outdated`) | Admins see a notice to run `db migrate`. |
| Google sign-in not configured | The main listener answers 503; the local-admin listener works. |
| Worker stopped during a job | The next worker marks the job failed with `worker_interrupted`. |
| Not enough space for a backup | Refused before writing; recorded as a failed attempt (`insufficient_space`). |

## 7. Limits

- One host, one PostgreSQL database, one active worker. No high availability.
- Device data enters through bundles and the Apple Health sync; there is no import of new
  device exports (Huawei) yet.
  Clinical documents enter through bundles or intake (web or Telegram), drafted by a person or by
  the agent through the intake service, and accepted only in the web app
  ([intake-guide.md](intake-guide.md)).
- Per-subject scoping is enforced in the backend, not by PostgreSQL row-level security.

Open work: [backlog.md](backlog.md).

## 8. Documentation map

| Document | Content |
|---|---|
| [deployment-local.md](deployment-local.md) | Install, configure, operate, back up, restore, update, sanity tests |
| [deployment-kubernetes.md](deployment-kubernetes.md) | Development deployment on Kubernetes with Helm |
| [intake-guide.md](intake-guide.md) | Using intake: web and Telegram, step by step; operator setup; troubleshooting |
| [components/database.md](components/database.md) | PostgreSQL, logins, migrations |
| [components/web-backend.md](components/web-backend.md) | Web API service |
| [components/web-ui.md](components/web-ui.md) | React web app |
| [components/agent-api.md](components/agent-api.md) | Read-only REST and MCP API for the agent |
| [components/intake-service.md](components/intake-service.md) | Intake drafting service for the agent |
| [components/device-ingest.md](components/device-ingest.md) | Phone uploads (PulsHealth) and pairing |
| [components/worker-and-jobs.md](components/worker-and-jobs.md) | Job queue and worker |
| [components/proxy-and-sign-in.md](components/proxy-and-sign-in.md) | Nginx, oauth2-proxy, local admin |
| [components/bundles-and-backups.md](components/bundles-and-backups.md) | Bundles, backups, secrets commands |
| [components/hermes.md](components/hermes.md) | Hermes chat agent |
| [reference/data-model.md](reference/data-model.md) | Schemas, tables, constraints, logins |
| [reference/clinical.md](reference/clinical.md) | Clinical evidence rules and read surface |
| [reference/wellbeing.md](reference/wellbeing.md) | Wellbeing metrics, defaults, derivation rules |
| [reference/web-app.md](reference/web-app.md) | Screens, endpoints, roles per route, chart rules |
| [reference/bundle.md](reference/bundle.md) | Bundle format and commands |
| [cli.md](cli.md), [configuration.md](configuration.md) | Generated command and settings references |
| [backlog.md](backlog.md) | Open work |
