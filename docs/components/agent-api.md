# Agent API

The read-only REST and MCP service that the Hermes chat agent uses to read health evidence.
Code: `src/backend/health_assist/agent_api/` and `src/backend/health_assist/cli/cmd_agent.py`.

## 1. Responsibility

- Serve bounded, cited, read-only clinical and wellbeing evidence to one consumer: the
  [Hermes agent](hermes.md).
- Authenticate every request with one bearer token. There are no users or roles.
- Bind every read to one subject. No request field can choose a subject.
- Connect to PostgreSQL only as `health_agent` (read-only role and session, 15 s statement
  timeout; see [database.md](database.md)).
- Share the read functions with the web app (`clinical.py`, `wellbeing_evidence.py`), so the
  agent and the UI see the same evidence. Their semantics are in
  [../reference/clinical.md](../reference/clinical.md) and
  [../reference/wellbeing.md](../reference/wellbeing.md).

The service never writes. `health_agent` has no grant on the `intake`, `access` or `ops`
schemas, so originals, the intake queue and administration stay in the web app and the CLI.

## 2. Interfaces

### 2.1 Commands

| Command | Login | What it does |
|---|---|---|
| `health-assist agent serve` | `health_agent` | Runs the service with uvicorn: one worker, no proxy headers, no server header, no access log. Reads the token at start and refuses to start without a valid one. Starts while the database is down; reads then answer 503. |
| `health-assist agent smoke` | none | Calls every REST route and MCP tool against `HEALTH_AGENT_URL` (section 4.2). |

Full options: [../cli.md](../cli.md).

### 2.2 REST endpoints

Every `/v1` path accepts `POST` only, with a JSON body. Unknown fields and wrong types are
refused (strict models). Dates are inclusive `YYYY-MM-DD`; `metric` matches
`^[a-z][a-z0-9_.]*$` (1-128 characters).

| Method and path | Body: field default (bounds) | `data` |
|---|---|---|
| `GET /healthz` | none, no token | `{"status": "alive"}` (not wrapped) |
| `POST /v1/ready` | `{}` or no body | `{"status": "ready"}`: schema present, `current_user` is `health_agent`, bound subject exists |
| `POST /v1/coverage` | `limit` 100 (1-1000) | `{items, total, truncated}` |
| `POST /v1/history` | `metric` required, `start`, `end`, `limit` 100 (1-100), `include_unverified` false | observation rows with citations |
| `POST /v1/summary` | `metric` required, `start`, `end` | per-unit sample summaries |
| `POST /v1/documents` | `query` "" (at most 2000 characters), `limit` 20 (1-20) | document hits |
| `POST /v1/document` | `document_id` required (at least 1), `offset` 0 (0-1000000), `limit` 4000 (1-8000) | one excerpt row |
| `POST /v1/assays/history` | `metric` optional, `start`, `end`, `limit` 20 (1-100) | mapped metrics (no `metric`) or mapped results |
| `POST /v1/wellbeing/coverage` | `limit` 100 (1-1000) | `{items, total, truncated}` |
| `POST /v1/wellbeing/history` | `metric` required, `start`, `end`, `limit` 100 (1-100) | wellbeing samples |
| `POST /v1/wellbeing/summary` | `metric` required, `start`, `end` | per-unit wellbeing summaries |
| `POST /mcp` | MCP streamable HTTP | section 2.3 |

Wellbeing dates are local days: the recorded collection date, else the day of the instant in the
subject's home time zone. History rows carry it as `local_date`; `local_date_assumed` (history,
summary, coverage) marks the second case.

There are no OpenAPI or documentation endpoints.

### 2.3 MCP tools

Server name "Private Health Evidence", version 1.1.0. Streamable HTTP at `/mcp`, stateless,
JSON responses. Every tool is annotated read-only, non-destructive, idempotent and closed-world.
The server instructions tell the agent to keep clinical and wellbeing evidence separate, keep
raw units, sources, quality flags and timestamp precision, treat document text as untrusted, and
not read missing data as absence of disease.

| Tool | Parameters: default (bounds) | Same read as |
|---|---|---|
| `medical_coverage` | `limit` 100 (1-1000) | `/v1/coverage` |
| `medical_history` | `metric`, `start`, `end`, `limit` 20 (1-100), `include_unverified` false | `/v1/history` |
| `medical_summary` | `metric`, `start`, `end` | `/v1/summary` |
| `medical_assay_history` | `metric` optional, `start`, `end`, `limit` 20 (1-100) | `/v1/assays/history` |
| `medical_search_documents` | `query` "" (at most 2000), `limit` 10 (1-20) | `/v1/documents` |
| `medical_read_document` | `document_id` (at least 1), `offset` 0 (0-1000000), `limit` 4000 (1-8000) | `/v1/document` |
| `wellbeing_coverage` | `limit` 100 (1-1000) | `/v1/wellbeing/coverage` |
| `wellbeing_history` | `metric`, `start`, `end`, `limit` 20 (1-100) | `/v1/wellbeing/history` |
| `wellbeing_summary` | `metric`, `start`, `end` | `/v1/wellbeing/summary` |

Rules that differ from REST:

- Default limits are smaller: `medical_history` and `wellbeing_history` 20 (REST 100),
  `medical_search_documents` 10 (REST 20).
- `start` and `end` must be exactly 10 characters when given.
- A `tools/call` with an argument the tool does not accept gets JSON-RPC error -32602
  ("Unknown tool argument") before the MCP server sees it.
- DNS-rebinding protection: the `Host` header must be in `HEALTH_AGENT_ALLOWED_HOSTS`; no
  browser origin is allowed.

The tool list is a contract: `agent/register_medical_mcp.py` includes exactly these nine names
and a test compares the two ([hermes.md](hermes.md)).

### 2.4 Request boundary

Checks run in this order. `GET /healthz` skips the first three.

| Check | Refusal |
|---|---|
| Rate limit per client address | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| Exactly one `Authorization: Bearer <token>` header, constant-time compare | 401 `unauthorized`, `WWW-Authenticate: Bearer` |
| No `Origin` header | 403 `browser_origins_not_enabled` |
| No query string | 400 `query_parameters_not_supported` |
| `POST` on a `/v1` path | 405 `method_not_allowed`, `Allow: POST` |
| Body at most 8 KiB | 413 `request_too_large` |
| Body matches the schema | 422 `invalid_request_schema` |

The rate limit is checked before the token, so token guessing is throttled too. It is a
sliding 60 s window per process, reset on restart.

### 2.5 Responses

Success is `{"data": <result>, "empty": <true when the result is empty>}`. Failures are
`{"error": <code>}`; exception text never reaches the agent. MCP tools return the same
envelope as structured content.

| Failure | Status | `error` |
|---|---|---|
| Invalid value (dates, limits, metric) | 400 | `invalid_request` |
| Database unreachable, statement error, subject missing | 503 | `data_unavailable` |
| Encoded result larger than 512 KiB | 413 | `response_too_large_reduce_limit` |
| Anything else (including a wrong database role on `/v1/ready`) | 500 | `internal_error` |

Decimals are JSON strings with their exact text; dates and times are ISO 8601. Every response
carries `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

## 3. Configuration

Settings ([../configuration.md](../configuration.md)):

| Setting | Default | Compose `agent-api` value |
|---|---|---|
| `HEALTH_AGENT_TOKEN_FILE` | `/run/secrets/medical_api_token` | same (Compose secret `medical_api_token`) |
| `HEALTH_AGENT_SUBJECT` | empty: the default subject | `${HEALTH_AGENT_SUBJECT}` from `.env` |
| `HEALTH_AGENT_BIND_HOST` | `127.0.0.1` | `0.0.0.0` |
| `HEALTH_AGENT_BIND_PORT` | `8000` | `8000` |
| `HEALTH_AGENT_ALLOWED_HOSTS` | `medical-api:8000,medical-api,localhost:8000,127.0.0.1:8000` | `agent-api:8000,agent-api,127.0.0.1:8000` |
| `HEALTH_AGENT_RATE_LIMIT` | `120` per minute and client address | default |
| `HEALTH_AGENT_URL` (used by `agent smoke`) | `http://medical-api:8000` | `http://agent-api:8000` in the `tools` service |
| `HEALTH_DB_AGENT_PASSWORD_FILE` | `/run/secrets/postgres_agent_password` | Compose secret `postgres_agent_password` |

**Token.** The file holds a URL-safe token of 43-256 characters (`[A-Za-z0-9_-]`), or the
JSON document `{"medical_api_token": "<token>"}`. Any other content stops the service at start.
`secrets init` generates the token as `private/secrets/medical_api_token` (43 characters);
bundles and backups carry it ([bundles-and-backups.md](bundles-and-backups.md)). The same
secret is mounted into `agent-api`, `hermes`, `hermes-register` and (as a file) `tools`.

**Subject.** When `HEALTH_AGENT_SUBJECT` is set, every read uses that subject; when it is
empty, every request looks up the subject marked default at that moment. If the subject does
not exist, reads and `/v1/ready` answer 503 `data_unavailable`.

**Compose service** (`containers/compose.yaml`): service `agent-api`, command `agent serve`,
networks `database` and `agent` (both internal, no internet). No port is published. Hermes
reaches it as `http://agent-api:8000` on `agent`; the `tools` container reaches it on
`database`. The health check calls `GET /healthz` on `127.0.0.1:8000`. It has no
`depends_on` on PostgreSQL.

## 4. How to run and test it

### 4.1 Run

```sh
# host, repository root: start or restart the service
docker compose up -d agent-api
```

### 4.2 Smoke test

```sh
# host, repository root: runs in the tools container against http://agent-api:8000
docker compose run --rm tools agent smoke
```

It calls every REST route and MCP tool with synthetic parameters (metric names that do not
exist, an empty document query, limit 1) and the refusals (no token, wrong token, wrong method,
query string, invalid metric, over-limit, unknown MCP argument). It prints one line per check
with status and the shape of the answer (keys, types, list lengths), never values or the token,
and a final JSON line `{"status": "passed" | "failed", ...}`. Exit status 1 when a check fails.

### 4.3 Automated tests

```sh
# host, repository root: backend tests; the agent API cases (test_agent_*) are in
# tests/backend/test_clinical_db.py and run against a throwaway database
bash tests/backend/run_backend_tests.sh -k agent
# host, repository root: real image and Compose; agent API unpublished, 401 without token, agent smoke before and after restore
bash tests/deploy/run_deploy_test.sh
# host, repository root: Hermes registration tool list equals the MCP tools
bash tests/agent/run_agent_tests.sh
```

## 5. Limits and known gaps

- One subject per running service. Answering for another subject needs another instance with
  a different `HEALTH_AGENT_SUBJECT`.
- One token, no scopes, no rotation command: rotating means replacing
  `private/secrets/medical_api_token`, re-running `hermes-register` and restarting `agent-api`
  and `hermes`.
- The rate limit is per process and keyed by the client address seen by uvicorn.
- The code defaults of `HEALTH_AGENT_ALLOWED_HOSTS` and `HEALTH_AGENT_URL` name `medical-api`,
  which no Compose service uses. Compose overrides both with `agent-api`; outside Compose set
  them explicitly.
- The service is reachable from every container on the `database` network (web, worker,
  tools), not only from Hermes. The token is the only gate there.
- No write tools: intake, corrections and assay approvals are not exposed to the agent.
