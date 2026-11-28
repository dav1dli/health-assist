# Web Backend

The FastAPI app behind the web UI. Package `src/backend/health_assist/web/`, started with
`health-assist web serve`. Endpoint contracts, roles and request rules are in
[../reference/web-app.md](../reference/web-app.md).

## 1. Responsibility

- Serve the JSON API under `/api` for the web UI.
- Verify the identity asserted by nginx and map it to a role and subject.
- Enforce role, subject scope, host, origin, rate and body limits on every request.
- Read with a read-only database login; write only through SQL functions with the writer
  login, recording the verified identity as the actor.
- Serve the built React app (`src/web/dist`) for every non-API path.
- Start and keep answering while PostgreSQL is down or the schema is empty.

It does not run jobs (the worker does, see [worker-and-jobs.md](worker-and-jobs.md)) and it
does not authenticate users (nginx and oauth2-proxy do, see
[proxy-and-sign-in.md](proxy-and-sign-in.md)).

## 2. Interfaces

### 2.1 Modules

| Module | Contents |
|---|---|
| `web/app.py` | `create_app()`: checks settings and schema files, reads proxy tokens, installs error handlers and the boundary middleware, registers routers, mounts the SPA, verifies every route's requirement. No database work at start-up |
| `web/identity.py` | Proxy header parsing and token check → `Identity(method, name)`; `Identity.key` is `google:<email>` or `local:<name>` |
| `web/principals.py` | `access.principals` lookup with a per-process cache; local identities are always admin |
| `web/authorization.py` | `require(...)` dependency (`public`, `identified`, `reader`, `user`, `admin`), start-up check that every route declares one, subject scoping (`resolve_subject`) |
| `web/middleware.py` | Host and Origin checks, identity, rate limits, JSON and body-size checks, security headers, last-resort 500 envelope |
| `web/limits.py` | Per-identity sliding-window rate limiter |
| `web/errors.py` | The error envelope `{error, message}` and exception mapping (database unavailable → 503, schema missing → 409, other → 500) |
| `web/static.py` | `SpaApp`: static files, SPA fallback, cache headers |
| `web/routers/*.py` | `system`, `subjects`, `overview`, `profile`, `clinical`, `wellbeing`, `admin_ops`, `admin_data`, `admin_intake`, `admin_access` |

Routers call the domain modules (`clinical.py`, `profile.py`, `wellbeing/`,
`operations.py`, `deletion.py`, `intake.py`, `access.py`); they hold no SQL beyond subject
lookups.

### 2.2 HTTP

| Path | Served by |
|---|---|
| `/api/healthz` | Liveness, public, no database |
| `/api/status`, `/api/me` | Any verified identity |
| `/api/**` (other) | Role-checked routers; unknown paths and methods → 404 envelope |
| everything else (GET, HEAD) | `SpaApp`: a file under the static directory, else `index.html` |

The full endpoint list is in [web-app.md §4](../reference/web-app.md#4-api-endpoints).

### 2.3 Database logins per request

| Request | Login | Notes |
|---|---|---|
| Every read route | `health_web_read` | Session `default_transaction_read_only=on` (client option and role default); 15 s role statement timeout; domain reads set shorter `SET LOCAL` timeouts |
| Principal lookup | `health_web_read` | `SELECT` on `access.principals` |
| `/api/status` | `health_web_read` | One direct, unpooled connection per call, so a dead server is seen at once |
| Profile, body-measurement, job, cancel, principal and subject writes | `health_web_write` | Through SQL functions; 30 s role statement timeout |
| Document deletion | both | Plan re-read as `health_web_read`, delete as `health_web_write` |
| `GET /api/admin/access/events` | `health_web_write` | Only this login may read `access.principal_events` |

Logins are pooled per login (`psycopg_pool`, created on first use, `min_size` 0). The
pool wait timeout is `HEALTH_DB_CONNECT_TIMEOUT`. Grants are defined in
`src/db/schema/*.sql`; login defaults in `src/db/roles.sql` (see
[database.md](database.md)).

### 2.4 Tables and functions used

The backend owns no tables. It reads the schemas `health`, `intake`, `assay`,
`wellbeing`, `profile`, `access` and `ops` (jobs, job events and results, backups,
migrations) within the grants of its logins. It writes only through SQL functions, for example `profile.add_entry`,
`wellbeing.add_body_measurement`, `ops.request_job`, `ops.cancel_job`,
`health.delete_filed_document`, `access.create_principal`, `access.update_principal`,
`health.update_subject`, `health.set_default_subject`. See
[../reference/data-model.md](../reference/data-model.md).

### 2.5 Command

`health-assist web serve` (`cli/cmd_web.py`) builds the app and runs uvicorn on
`HEALTH_BIND_HOST:HEALTH_BIND_PORT` with one worker, no proxy-header rewriting, no
`Server` header and no access log. Bad settings fail before binding. See
[../cli.md](../cli.md).

## 3. Configuration

All settings are environment variables; the full table is generated in
[../configuration.md](../configuration.md).

| Setting | Use |
|---|---|
| `HEALTH_DB_HOST`, `HEALTH_DB_PORT`, `HEALTH_DB_NAME`, `HEALTH_DB_CONNECT_TIMEOUT`, `HEALTH_DB_POOL_MAX_SIZE` | Database connection and pool size per login |
| `HEALTH_DB_WEB_READ_PASSWORD_FILE`, `HEALTH_DB_WEB_WRITE_PASSWORD_FILE` | Login passwords (files only) |
| `HEALTH_SCHEMA_DIR` | Schema files; the newest defines the expected version. Required at start |
| `HEALTH_PROXY_TOKEN_FILE` | Main (Google) listener token, ≥ 32 characters. Required unless `HEALTH_DEV_IDENTITY` is set |
| `HEALTH_LOCAL_PROXY_TOKEN_FILE` | Local-admin listener token; must differ from the main token. Missing: local sign-in disabled |
| `HEALTH_ALLOWED_HOSTS`, `HEALTH_ALLOWED_ORIGINS` | `Host` and `Origin` allowlists |
| `HEALTH_BIND_HOST`, `HEALTH_BIND_PORT` | Listen address (default `127.0.0.1:8600`) |
| `HEALTH_DEV_IDENTITY` | Development only: fixed `local:<name>` or `google:<email>`; requires a loopback bind |
| `HEALTH_STATIC_DIR` | Built web app. Empty or missing: API only, every other path 404 |
| `HEALTH_PRINCIPAL_CACHE_SECONDS` | Principal cache time, 0–60 (30) |
| `HEALTH_READ_RATE_LIMIT`, `HEALTH_WRITE_RATE_LIMIT` | Per identity per minute (600, 30) |
| `HEALTH_MAX_BODY_BYTES` | Largest API write body (8192) |
| `HEALTH_DOCUMENTS_DIR` | Evidence files of bundle-imported documents, for originals |
| `HEALTH_LOG_LEVEL` | Log level |

Secrets are read from files only; environment variables named `HEALTH_*_PASSWORD`,
`HEALTH_*_TOKEN` or `HEALTH_*_SECRET` are refused.

Compose (`containers/compose.yaml`, service `web`): image `health-assist:local` built by
`containers/Dockerfile` (the React build is copied to `/opt/health-assist/web`, which is
`HEALTH_STATIC_DIR`; schema files to `/opt/health-assist/schema`). Binds `0.0.0.0:8600`
on the internal `database` and `proxy` networks only; no published port. Allowed hosts
and origins derive from `HEALTH_PUBLIC_HOST`, `HEALTH_ADMIN_HOST` and the HTTPS ports.
Secrets: `postgres_web_read_password`, `postgres_web_write_password`,
`health_proxy_token`, `health_local_proxy_token`. `private/documents` is mounted
read-only at `/documents`. Read-only root filesystem, all capabilities dropped, uid from
`HEALTH_UID`. No `depends_on: postgres`. The container health check calls
`/api/healthz` with `Host: 127.0.0.1`.

## 4. How to run and test it

```sh
# host, repository root: build and start the stack (see ../deployment-local.md)
docker compose build
docker compose up -d --force-recreate web proxy
```

```sh
# host, repository root: run the backend without nginx (development; needs database
# settings and password files in the environment)
HEALTH_DEV_IDENTITY=local:dev HEALTH_STATIC_DIR=src/web/dist health-assist web serve
```

```sh
# host, repository root: backend unit and database tests in throwaway containers
bash tests/backend/run_backend_tests.sh
# only the web boundary, identity, authorization and static tests
bash tests/backend/run_backend_tests.sh -k "boundary or identity or authorization or static"
```

Relevant test files in `tests/backend/`: `test_identity.py` (header contract, forged
headers), `test_authorization.py` (role matrix, every route has a requirement),
`test_boundary.py` (host, origin, limits, body rules, headers), `test_static.py` (SPA
fallback, caching), and the `*_db.py` files for each router against a real database.

The end-to-end check with the built UI is `bash tests/web/run_web_test.sh`
([web-ui.md](web-ui.md)).

## 5. Limits and known gaps

- One uvicorn worker. Rate limits and the principal cache are per process and reset on
  restart.
- No OpenAPI schema or docs endpoint is served.
- No access log; unexpected exceptions are logged by type only (traceback at `DEBUG`).
- Intake is read-only: no decision endpoint.
- A home time-zone change does not queue a wellbeing refresh.
- Wellbeing reads beyond `/{metric}/view`, `bp/day` and `activity/workout-heart-rate`
  are served but unused by the UI.
