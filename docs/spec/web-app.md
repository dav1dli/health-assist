# Web App

Scope: the browser-facing product (the legacy "reviewer UI" / "Admin Console"): the Nginx front
door, the FastAPI backend (`app/reviewer_api.py`), the React SPA (`reviewer-ui/`), every HTTP
endpoint and screen as they exist in code, and the Target menu, roles, identity design and startup
behaviour. Data semantics behind the endpoints live in [clinical.md](clinical.md),
[wellbeing.md](wellbeing.md) and [data-model.md](data-model.md).

## 1. Current architecture

```text
Browser ─HTTPS─► reviewer-proxy (nginx, container :8443, LAN CIDR allowlist)
                   ├─ default:  auth_basic (one shared htpasswd) ──────────────► reviewer-ui :8600
                   └─ overlay:  oauth2-proxy (Google, email allowlist) ────────► reviewer-ui :8600
reviewer-ui = uvicorn app.reviewer_api:app (1 worker) + static SPA ─► PostgreSQL as health_reviewer_ui
```

| Aspect | Current fact | Source |
|---|---|---|
| Containers | `reviewer-ui` (backend + built SPA), `reviewer-proxy` (nginx 1.28), optional `reviewer-google-auth` (oauth2-proxy v7.15) — all in compose profile `reviewer-ui` | legacy: compose.yaml:222, compose.yaml:261, compose.reviewer-google.yaml:15 |
| Networks | backend on `database_net` + `reviewer_proxy_net` (both `internal`); proxy on `reviewer_proxy_net` + `proxy_ingress_net`; only the proxy publishes a port | legacy: compose.yaml:240, compose.yaml:291, compose.yaml:351 |
| Image | multi-stage: `npm ci && npm run build` (tsc + vite), then python:3.13-slim with `app/` and `reviewer-ui/dist` | legacy: Dockerfile.reviewer-ui:1 |
| Process | `app.secret_entrypoint` stages `postgres_reviewer_ui_password` to a tmpfs, drops to uid 10001, execs uvicorn with `--workers 1 --no-access-log --no-server-header --no-proxy-headers` | legacy: app/secret_entrypoint.py:35, compose.yaml:228 |
| DB role | every endpoint connects as `health_reviewer_ui` (read + narrow writes via grants and SECURITY functions); no read-only login is used by the web app | legacy: app/database.py:13, app/operations.py:22, app/wellbeing_profile.py:38 |
| Statement timeout | role default 120 s; operations, profile and deletion set `SET LOCAL statement_timeout='5s'` | legacy: app/database.py:25, app/operations.py:23 |
| Startup | lifespan is empty; no DB access at startup. Compose still gates start on `postgres: service_healthy` | legacy: app/reviewer_api.py:155, compose.yaml:256 |
| Health | `GET /api/healthz` returns static `{status:'alive', component:'admin-console', version:'0.8.0', operator_version}`; no DB check. Container healthcheck calls it with a forced `Host` | legacy: app/reviewer_api.py:189, compose.yaml:251 |
| Static assets | `StaticFiles(directory=reviewer-ui/dist, html=True)` mounted at `/` only if the directory exists; `html=True` serves `index.html` for directories but has no SPA fallback for arbitrary paths | legacy: app/reviewer_api.py:534 |

### 1.1 Authentication today

| Mode | Gate | Identity reaching backend |
|---|---|---|
| Default | nginx `satisfy all`: source IP in one hard-coded LAN CIDR **and** HTTP Basic Auth against one shared htpasswd file | none — `Authorization` is forwarded but never read |
| Google overlay (`-f compose.reviewer-google.yaml`) | nginx config swapped to `reviewer-proxy-google.conf`: same CIDR allowlist, **no Basic Auth**; all traffic proxied to oauth2-proxy, which enforces Google login + `--authenticated-emails-file` allowlist, then proxies to the backend | none — `--pass-user-headers=false`, `--pass-basic-auth=false` |
| `/_proxy_health` | 127.0.0.1 only, returns 204 | n/a |

legacy: reviewer-proxy.conf:19, reviewer-proxy-google.conf:25, compose.reviewer-google.yaml:19.

**`operation_actor`.** All writes are attributed to `'operator:' + HEALTH_REVIEWER_UI_ID[:100]`
(legacy: app/reviewer_api.py:355). Compose sets `HEALTH_REVIEWER_UI_ID: ${USER:-local-reviewer}`,
i.e. the host shell user who ran `docker compose` (legacy: compose.yaml:233). Every person, Basic
or Google, is recorded as the same actor. The review decision path rebuilds the same string inline
(legacy: app/reviewer_api.py:524). Request bodies cannot supply an actor: models use
`extra='forbid'` and tests post `actor` fields expecting 422 (legacy: tests/test_reviewer_api.py:236).
`/api/operations/overview` hard-codes `identity: 'shared_local_operator'` (legacy: app/operations.py:34)
and the UI header shows a static "Local-only · no sign-in" badge (legacy: reviewer-ui/src/main.tsx:350).

oauth2-proxy settings in force (legacy: compose.reviewer-google.yaml:19-42): provider google,
scope `openid email`, PKCE `S256`, cookie `__Host-reviewer_google` (Secure, HttpOnly, SameSite=Lax,
8 h expiry, 1 h refresh), `--reverse-proxy=false`, `--skip-provider-button`, request/auth logging
off. The proxy integration test verifies: spoofed `X-Forwarded-Email`/`X-Auth-Request-User` do not
authenticate, non-allowlisted and unverified emails are refused, cookie flags, and that neither
state, code nor email reach logs (legacy: tests/test_reviewer_google_proxy.py:175).

### 1.2 Middleware and request boundaries

| Layer | Behaviour | Source |
|---|---|---|
| Host check | `Host` must be in `{127.0.0.1:P, localhost:P, BIND:P}` ∪ `REVIEWER_UI_EXTRA_HOSTS` (P = `REVIEWER_UI_PORT`, default 8600) else **421** `host_not_allowed`. Nginx forwards the client `$http_host`, so the proxied hostname must be listed | legacy: app/reviewer_api.py:34, :174 |
| Origin check | if `Origin` present it must be in the analogous `http://` set ∪ `REVIEWER_UI_EXTRA_ORIGINS` else **403** `origin_not_allowed` | legacy: app/reviewer_api.py:179 |
| Security headers (all responses incl. static) | `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, CSP `default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self'; worker-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'` | legacy: app/reviewer_api.py:182 |
| `OperationRequestBoundary` (ASGI) | for POST to `/api/operations*`, `/api/profile/entries`, `/api/profile/activity-goals`, `/api/stats/weight/muscle-mass`, `/api/browse/documents/*/delete`: require `Content-Type: application/json` (**415**), `OPERATION_LIMITER` 10/min (**429**), body ≤ 4096 bytes (**413**); errors as `{"error": code}` | legacy: app/reviewer_api.py:114 |
| Stats helper `stats_result` | `STATS_LIMITER` 120/min (**429**), `BoundedSemaphore(4)` non-blocking (**503** "stats temporarily busy"), ProfileConflict→409, ValueError/TypeError→400, psycopg.Error→503 with caller text, `None`→404, encoded JSON > 512 KiB→413 | legacy: app/reviewer_api.py:195 |
| Operations helper `operation_result` | JobConflict→409, ValueError/TypeError→400, psycopg.Error→503, any other→500 "operation unavailable" | legacy: app/reviewer_api.py:339 |
| Validation errors | `/api/stats/*`→422 `invalid_stats_request`; `/api/operations*`, `/api/profile*`, `*/delete`→422 `invalid_operation_request`; everything else FastAPI default `{"detail":[...]}` | legacy: app/reviewer_api.py:164 |
| OpenAPI | `docs_url`, `redoc_url`, `openapi_url` disabled | legacy: app/reviewer_api.py:160 |

`RateLimit` is a process-local sliding window (deque + lock) imported from `app.api`
(legacy: app/api.py:38). Limits are global, not per identity, and reset on restart.

## 2. Endpoint inventory (current)

All endpoints use DB role `health_reviewer_ui`. "Stats" = `stats_result` (120/min, 4 concurrent,
512 KiB cap). "Op" = `operation_result`. "Boundary" = `OperationRequestBoundary` (JSON, 10/min, 4 KiB).
Date params are `YYYY-MM-DD` strings (`max_length=10`); `source`/`after_source` are 64-hex source keys.

### 2.1 System

| Method | Path | Params / caps | Response | Screen |
|---|---|---|---|---|
| GET | `/api/healthz` | — | static liveness + versions | sidebar footer ("API x.y.z" or "offline") |

### 2.2 Intake review (approval queue)

| Method | Path | Params / caps | Response | Wrapper | Screen |
|---|---|---|---|---|---|
| GET | `/api/review/queue` | `start,end,query≤200,kind≤100,limit 1–100 (50),offset 0–100000` | `{items,limit,offset}` | none (ValueError→400) | Approval queue |
| GET | `/api/review/documents/{id}` | id string | upload + latest proposal + decisions + review intents | none (ValueError→404) | Review detail |
| GET | `/api/review/documents/{id}/original` | — | streamed bytes, `inline`, stored media type | none (integrity→409) | Review viewer |
| POST | `/api/review/documents/{id}/decision` | `{source_sha256,revision,proposal_sha256,decision:accept\|reject,reason 5–2000,original_reviewed,acknowledge_clarifications}`; accept requires `original_reviewed` | store result | none — **not** under Boundary | Decision dialog |

legacy: app/reviewer_api.py:413, :491, :500, :517.

### 2.3 Filed documents (clinical library)

| Method | Path | Params / caps | Response | Wrapper | Screen |
|---|---|---|---|---|---|
| GET | `/api/browse/documents` | same filters as queue | `{items,limit,offset}` (filename, path, kind, display_date, record/observation counts) | none | Browse |
| GET | `/api/browse/documents/{id}` | `offset 0–1e6, limit 1–8000` | text page + `next_offset`, observations, accepted proposal, trust note | none | Filed document |
| GET | `/api/browse/documents/{id}/original` | — | streamed original (hash-verified) | none | Filed viewer |
| GET | `/api/browse/documents/{id}/deletion` | — | deletion plan: hashes, revision, `accepted`, `can_delete`, `affected_mapped_results`, `deletion_mode` | Op | Delete dialog |
| POST | `/api/browse/documents/{id}/delete` | `{source_sha256,revision?,proposal_sha256?,accepted,filename≤255,reason 5–500,confirmed:true}` | `{document_id,deleted,deletion_mode:'remove_from_active_library_retain_audit'}`; conflict→409 | Op + Boundary | Delete dialog |

legacy: app/reviewer_api.py:426-488, app/document_deletion.py:20, :49.

### 2.4 Wellbeing stats

| Method | Path | Params / caps | Response (summary) | Screen |
|---|---|---|---|---|
| GET | `/api/stats/sleep/series` | `start,end,resolution day\|week\|month,source?,after_source?` | `{method,start,end,resolution,sources,next_source,selected_source,buckets}` | Stats › Sleep |
| GET | `/api/stats/sleep/day` | `day,source,after −1…,limit 1–100,session?` | day summary + paged items + sessions | **unused by UI** |
| GET | `/api/stats/sleep/timing` | `start,end,source` | sessions/intervals, `truncated` | Stats › Sleep |
| GET | `/api/stats/sleep/graph` | `day,source` | summary, segments, sessions, `truncated` | Stats › Sleep (day) |
| GET | `/api/stats/sleep/evidence` | `day,source,ordinal` | ≤20 citations, `truncated` | Stats › Sleep (evidence) |
| GET | `/api/stats/weight/series` | as sleep series | sources + buckets | Stats › Weight |
| GET | `/api/stats/weight/day` | `day,source,after≥0,limit 1–100` | summary (unit, `unit_basis`), height, BMI, category, change, samples | Stats › Weight (day) |
| GET | `/api/stats/weight/muscle-mass` | `day` | `{revision,entry}` | Stats › Weight (day) |
| POST | `/api/stats/weight/muscle-mass` | `{day,mass_kg?≤10 chars,expected_revision}`; Boundary | saved row; 409 on revision conflict | Stats › Weight (day) |
| GET | `/api/stats/bp/series` | as sleep series | sources + buckets + reference policy | Stats › Blood pressure |
| GET | `/api/stats/bp/day` | `day,source,after?≤64,limit 1–100` | paired readings, classification, pulse | Stats › Blood pressure |
| GET | `/api/stats/activity/series` | `start,end,metric move\|exercise\|steps,resolution hour\|day\|week\|month,source?,after_source?` | sources, buckets, breakdown, hourly flags | Stats › Activities |
| GET | `/api/stats/activity/day` | `day,source,after?,limit 1–100 (50)` | summaries + paged workouts | Stats › Activities |
| GET | `/api/stats/activity/workout` | `source,workout≤64` | workout evidence | Stats › Activities |
| GET | `/api/stats/activity/workout-heart-rate` | `source,workout` | track + samples | Stats › Activities |
| GET | `/api/stats/heart-rate/series` | `start,end,resolution day\|month,source?` | sources + buckets | Stats › Heart rate |
| GET | `/api/stats/heart-rate/day` | `day,source` | samples | Stats › Heart rate (day) |

All via Stats wrapper. legacy: app/reviewer_api.py:219-336.

### 2.5 Profile

| Method | Path | Params / caps | Response | Screen |
|---|---|---|---|---|
| GET | `/api/profile` | `before?` revision cursor | `{revision,birth,height,entries≤100,next_cursor}` | Profile |
| POST | `/api/profile/entries` | `{kind birth_date\|height,birth_date?,height_cm?,effective_date?,expected_revision}`; Stats + Boundary | saved; 409 on conflict | Profile |
| GET | `/api/profile/activity-goals` | `before?` | `{revision,move_kcal,steps,is_default,entries≤50,next_cursor}` (defaults when unset) | Profile › goals; Activities chart |
| POST | `/api/profile/activity-goals` | `{move_kcal 1–10000,steps 1–100000,expected_revision}`; Stats + Boundary | saved; 409 | Profile › goals |

legacy: app/reviewer_api.py:359-379, app/wellbeing_profile.py:35-149.

### 2.6 Operations

| Method | Path | Params / caps | Response | Screen |
|---|---|---|---|---|
| GET | `/api/operations/overview` | — | `{database:'reachable',latest_migration,recent_imports≤10,active_jobs≤4,job_kinds,worker:'operator_run',backup_monitoring:'not_configured',identity}` | Operations |
| GET | `/api/operations/jobs` | `limit 1–100 (25), before?` UUID cursor | `{items,next_cursor}` | Operations |
| GET | `/api/operations/jobs/{id}` | UUID | `{job,events≤100,events_truncated}`; 404 | Operations › audit |
| POST | `/api/operations/jobs` | `{kind database_check\|validate_medical\|import_medical, request_id UUID, reason 5–500, confirmed:true}`; Boundary | queued job, **202**; 409 conflict/queue full | Operations |
| POST | `/api/operations/jobs/{id}/cancel` | `{reason 5–500}`; Boundary | job; 409 unless queued | Operations › audit |

Requests only enqueue rows via `ops.request_job`; execution happens out of band in
`python -m app.operations run-next` as `health_migrator` under an advisory lock
(legacy: app/operations.py:60, :112). The web app never executes jobs.

## 3. Current screens

Navigation is a single `App` component with `section` state mirrored to `?view=`
(`pending` default, `browse`, `stats`, `profile`, `operations`); `pushState`/`popstate` keep back/forward
working; switching away from Stats strips Stats params (legacy: reviewer-ui/src/main.tsx:150-198).
There is no router library and no deep link to a document or job.

| Sidebar group | Screen | What it shows / interactions | Endpoints | Empty / error today |
|---|---|---|---|---|
| DOCUMENTS | Approval queue (`view=pending`) | Table of uploads (title/filename, date, kind, revision, caveat count, status); filters query/from/to/kind; 50-row pages; sidebar badge counts non-accepted rows on the loaded page | review/queue | "No uploads awaiting review"; error banner from `detail` or "Request failed (N)" |
| | Review detail | Split view: original (PDF via pdf.js, image, or Markdown in 30k-char sections with raw toggle, 10 MiB cap) + extracted proposal (patient, medications, pharmacy, labs, caveats, prior decisions); Approve/Reject open a dialog requiring reason ≥5, "inspected original" for accept, caveat acknowledgement when present | review/documents/{id}, …/original, …/decision | "No structured proposal yet"; PDF render error message keeps download link |
| | Browse (`view=browse`) | Filed documents table (filename, path, date, kind, records, observations) with same filters | browse/documents | "No filed documents found" |
| | Filed document | Original or source text (+"Load more text"), recognized records (accepted proposal facts, observations with qualifier/unit/quality/reference), **Delete** button | browse/documents/{id}, …/original | "No linked structured records"; "Original file unavailable" |
| | Delete dialog | Plan (filename, id, SHA-256, affected mapped results); if `can_delete`: type exact filename, reason, checkbox; protected sources show a refusal | …/deletion, …/delete | toast "Document deleted from active use; audit retained" |
| WELLBEING | Stats (`view=stats`) | Tabs Activities (Move/Exercise/Steps), Sleep, Body (Weight/Blood pressure/Heart rate); windows Day/Week/Month/Year/3 Years/10 Years (no Day for BP); prev/next/current, calendar picker; per-chart source selection ("More sources" via `after_source`), day drill-down, evidence; Weight day shows BMI, muscle-mass self-report form | stats/* , profile/activity-goals | "Select a metric"; per-chart "No refreshed … for this period"; banner "Some Stats link parameters were invalid; defaults were used" |
| | Profile (`view=profile`) | Activity goals card (save, history); date of birth (+age), height with effective date, "mark unknown"; append-only entry history with "Load more" | profile, profile/entries, profile/activity-goals | "No entries yet"; error banner with "Reload profile" |
| SYSTEM | Operations (`view=operations`) | Health tiles (DB, latest migration, active jobs n/4, worker, backups "Not monitored", identity "Shared local operator"); request form (kind, reason, confirm); job history with cursor paging; recent imports; job audit panel with cancel for queued jobs | operations/* | "No job requests"; "No job selected" |

Stats URL state: `group`, `metric`, `window`, `anchor` (date), `source` (64-hex, only with a metric);
invalid values fall back to defaults (`activity`, none, `Month`, today) and set the warning banner
(legacy: reviewer-ui/src/Stats.tsx:25-55). Date math is UTC calendar based
(legacy: reviewer-ui/src/stats-time.ts:30). Lazy-loaded chart modules per metric
(legacy: reviewer-ui/src/Stats.tsx:15). Front-end unit tests cover the pure plot/time helpers only
(legacy: reviewer-ui/tests/*.test.mjs).

**When the DB is down or the schema is empty today** (from code reading, not executed): stats,
profile and operations endpoints catch `psycopg.Error` and return 503 with a per-area message, so
each card shows its own banner; queue, browse and review endpoints do not catch it and return an
unhandled 500, shown as "Request failed (500)". `/api/healthz` stays green. An empty schema raises
`UndefinedTable` (a `psycopg.Error`) and so renders as the same errors — there are no empty states
for a fresh database.

## 4. Target

### 4.1 Roles

| Role | May |
|---|---|
| `admin` | everything, including all ADMIN screens and endpoints |
| `user` | all APP USAGE screens; edit Profile (birth date, height, activity goals, home time zone) |
| `reader` | all APP USAGE screens, read-only |

User and reader are bound to one subject; admin sees all subjects through a subject switcher (default subject preselected). Every data route resolves the subject from the identity (admin: the `subject` query parameter, else default) and never from the request body. See [data-model.md](data-model.md) §8.
| (unknown) | nothing: 403 on every API route except `/api/healthz`, `/api/status`, `/api/me` |

The backend enforces a required role on **every** route; hiding menu items is cosmetic.
`reader` requests use a read-only DB login (SELECT grants, `default_transaction_read_only=on`);
`user`/`admin` writes use the writer login. Admin-only reads may use the writer login.

### 4.2 Menu and routes

Path routes replace `?view=`; the backend must serve `index.html` for any non-`/api` GET
(SPA fallback). Window/anchor/source stay as query params.

| Menu | Route | Min role | API used |
|---|---|---|---|
| Overview | `/overview` (also `/`) | reader | `GET /api/overview` (new) |
| Clinical › Lab results | `/clinical/labs`, `/clinical/labs/:metric` | reader | `GET /api/clinical/labs`, `…/labs/{metric}/history`, `…/labs/{metric}/summary` (new) |
| Clinical › Documents | `/clinical/documents`, `/clinical/documents/:id` | reader | `GET /api/clinical/documents`, `…/{id}`, `…/{id}/original` (moved from `/api/browse/*`) |
| Clinical › Clinical stats | `/clinical/stats` | reader | design pending; placeholder screen |
| Wellbeing › Activity | `/wellbeing/activity?metric=move\|exercise\|steps` | reader | `/api/wellbeing/activity/*`, `GET /api/profile/activity-goals` |
| Wellbeing › Sleep | `/wellbeing/sleep` | reader | `/api/wellbeing/sleep/*` |
| Wellbeing › Body | `/wellbeing/body/weight`, `/…/blood-pressure`, `/…/heart-rate` | reader | `/api/wellbeing/{weight,bp,heart-rate}/*`; muscle mass is a body measurement (wellbeing.md §8), not a profile route |
| Profile | `/profile` | reader (view), user (edit) | `GET /api/profile`, `GET /api/profile/history`, `POST /api/profile/entries` (user), activity goals GET/POST (POST user), `PUT /api/profile/timezone` (user); see §8 Profile |
| Admin › Intake | `/admin/intake`, `/admin/intake/:id` | admin | current `/api/review/*` (rework web-first later) |
| Admin › Data | `/admin/data` | admin | document deletion plan/delete, data refresh/import jobs (`POST /api/admin/jobs` kinds) |
| Admin › Operations | `/admin/operations`, `/admin/operations/jobs/:id` | admin | job history/detail/cancel, `GET /api/admin/system-status` (new) |
| Admin › Access | `/admin/access` | admin | principals CRUD (new) |

Existing stats endpoints keep their parameters and caps; only the prefix moves
(`/api/stats/X` → `/api/wellbeing/X`) and `/api/stats/sleep/day` is dropped unless a screen needs it.
Every existing GET is `reader`; every existing POST is `user` (profile, goals) or
`admin` (review decision, deletion, jobs, cancel).

### 4.3 New endpoints

| Method | Path | Role | Contract |
|---|---|---|---|
| GET | `/api/healthz` | none | liveness only; never touches the DB |
| GET | `/api/status` | any authenticated identity (no DB role lookup) | `{app_version, database: 'ok'\|'unavailable'\|'schema_empty'\|'schema_outdated', schema_version?}`; 200 even when DB down |
| GET | `/api/me` | any | `{subject, auth_method:'google'\|'local', role\|null, display}`; role null → UI shows "no access" |
| GET | `/api/overview` | reader | latest key values per area (latest weight, BP, resting HR/activity totals, latest lab results with dates) + recent activity (recent documents filed, recent imports); every value carries domain, date and source; empty arrays when no data |
| GET | `/api/clinical/labs` | reader | clinical coverage: metric, unit, unit_status, origin, qualifier, count, first/last date (existing `medical_tools.coverage`, legacy: app/medical_tools.py:27) |
| GET | `/api/clinical/labs/{metric}/history` | reader | `start,end,limit≤100,include_unverified` → rows with value, qualifier, unit, reference fields, quality, citations (legacy: app/medical_tools.py:37); mapped-assay series via `assay_history` (legacy: app/medical_tools.py:32) |
| GET | `/api/clinical/labs/{metric}/summary` | reader | per-unit count/min/max/sample mean + citations (legacy: app/medical_tools.py:77) |
| GET | `/api/admin/system-status` | admin | DB reachable, server version, latest migration, active jobs, last backup (time + result; source unverified — backup metadata location to be defined), app/operator versions |
| GET/POST | `/api/admin/access/principals` | admin | list; create `{subject, auth_method, role, note?}` |
| PATCH/DELETE | `/api/admin/access/principals/{id}` | admin | change role / disable; cannot remove the last enabled admin path (local admin always remains) |

Lab results UI: metric list from coverage → per-metric trend chart + table; reference range shown
as recorded text per value (no recomputation); unverified units/quality hidden unless toggled.

### 4.4 Database unavailable / empty schema

| State | Backend | UI |
|---|---|---|
| DB unreachable at start | app starts (no DB in lifespan; compose must not hard-depend on postgres health). `/api/healthz` 200; `/api/status` `database:'unavailable'`; all data routes 503 `{"error":"database_unavailable"}` | app shell calls `/api/status` first; on `unavailable` renders only a full-page "Database unavailable" message with retry/backoff polling; no menu |
| DB reachable, schema empty (no `health.schema_migrations` / tables) | `/api/status` `schema_empty`; read routes catch SQLSTATE `42P01`/`3F000` and return their normal shape with empty arrays; write routes 409 `schema_not_initialized` | normal UI; every screen has an explicit empty state ("No lab results yet", "No sleep data for this period"); admin sees a "schema not initialized" notice on Operations |
| DB lost mid-session | 503 `database_unavailable` | global client interceptor switches to the unavailable page |

Role mapping needs `access.principals`; when the DB is unavailable or the table is absent only the
local admin can be resolved (`auth_method=local` ⇒ admin without a DB lookup). Google identities get
`role:null` and see the unavailable/empty message only.

## 5. Target identity design (option A)

### 5.1 Front door

| Listener | Auth | Exposure |
|---|---|---|
| Main HTTPS listener | nginx `auth_request` to oauth2-proxy (`/oauth2/auth`); unauthenticated → `/oauth2/start` | LAN (and later wider) |
| Local admin listener | nginx `auth_basic` with a dedicated htpasswd | separate port or hostname, LAN-only `allow`/`deny`; never the Google path |
| Backend | uvicorn on an `internal` network, no published port | reachable only from nginx |

Implemented with `auth_request` (not "oauth2-proxy as upstream"), so nginx, not oauth2-proxy,
sets the identity headers (`containers/nginx/`). Without Google sign-in (`HEALTH_GOOGLE_SIGNIN=off`,
the default) the main listener answers 503 and never proxies; only the local-admin listener
reaches the app. With oauth2-proxy down the main listener fails closed (500). The oauth2-proxy
allowlist file stays as the outer gate; `access.principals` decides the role
([deployment-local.md](../deployment-local.md)).

### 5.2 Header contract (nginx → backend)

| Header | Main listener | Local admin listener |
|---|---|---|
| `X-Health-Auth-Method` | `google` | `local` |
| `X-Health-Subject` | `$upstream_http_x_auth_request_email` (lower-cased by backend) | `$remote_user` |
| `X-Health-Proxy-Token` (proposed) | shared secret from a mounted file | same |

Spoofing prevention: every `location` that proxies to the backend uses `proxy_set_header` for all
three headers unconditionally (empty string when unset), which replaces any client-supplied value;
nginx also clears `Authorization` towards the backend. The backend rejects requests with a missing
or mismatched proxy token (if adopted), rejects duplicate identity headers, accepts
`auth_method=local` only together with the expected listener marker, and runs with
`--no-proxy-headers` and the existing Host/Origin allowlists. A test must send forged
`X-Health-*`, `X-Forwarded-Email` and `X-Auth-Request-*` headers on both listeners and assert they
are ignored (extending legacy: tests/test_reviewer_google_proxy.py:175).

oauth2-proxy settings that matter: `--set-xauthrequest=true`, `--reverse-proxy=true` (behind
nginx), `--upstream=static://202`, `--scope=openid email`, PKCE S256, `__Host-` cookie Secure +
HttpOnly + SameSite=Lax, bounded expiry/refresh, unverified emails refused (default), logging of
requests/auth disabled. Keep `--authenticated-emails-file` as an outer gate or use
`--email-domain=*` and rely on `access.principals` default-deny — open decision.

### 5.3 `access.principals`

| Column | Meaning |
|---|---|
| `id` | identity key |
| `auth_method` | `google` (local admin is not stored; it is always admin) |
| `subject` | normalized (lower-case) verified email |
| `role` | `admin` \| `user` \| `reader` |
| `enabled` | soft disable; rows are never hard-deleted (audit) |
| `created_at/by`, `updated_at/by` | audit |

Lookup: `local` ⇒ admin; `google` ⇒ enabled row with matching subject ⇒ role; otherwise no role
(403). A Google account becomes admin only via an explicit row. Cache lookups briefly (proposed
≤60 s) so role changes apply quickly.

### 5.4 Audit actor

Writes record `google:<email>` or `local:<username>` instead of `operator:$USER`, in
`ops.jobs.requested_by`, `ops.job_events.actor`, `intake.decisions.reviewer`,
`wellbeing_profile.*.recorded_by`, deletion audit, and principals. The actor
comes only from the verified request identity, never from the body. Existing caps differ (actor
truncated to 100 chars, decision reviewer ≤200; legacy: app/reviewer_api.py:356,
app/intake/store.py:542); emails can be 254 chars, so column limits must be checked (unverified per
table).

## 6. Known issues in current code

| # | Issue | Evidence |
|---|---|---|
| 1 | One 535-line module mixes intake review, clinical library, deletion, wellbeing stats, profile, operations; one DB role for all | legacy: app/reviewer_api.py:23 |
| 2 | Profile, goals and muscle-mass writes run through `stats_result`, consuming the read limiter (120/min) and semaphore, on top of the 10/min Boundary limiter | legacy: app/reviewer_api.py:289, :364, :376 |
| 3 | `stats_result` default `unavailable='sleep data unavailable'`; sleep routes rely on the default, any new caller that forgets it reports sleep; 404 text is "stats data not found" for profile too | legacy: app/reviewer_api.py:195, :210 |
| 4 | Error shapes differ: Boundary/validation use `{"error"}`, HTTPException uses `{"detail": str}`, default validation `{"detail": [...]}`, uncaught exceptions plain-text 500. Queue/browse/review/decision do not catch `psycopg.Error` | legacy: app/reviewer_api.py:142, :164, :413-531 |
| 5 | Six separate fetch helpers; only one reads `error`; five call `response.json()` on failure without a guard, so a non-JSON 500 shows a JSON parse error | legacy: reviewer-ui/src/main.tsx:117, Profile.tsx:14, activity-api.ts:1, SleepChart.tsx:16, WeightChart.tsx:11, BPChart.tsx:24 |
| 6 | `str(error)` returned to client for decision failures (store messages) | legacy: app/reviewer_api.py:527-530 |
| 7 | `GET /api/review/documents/{id}` maps every ValueError, including `IntakeOperationError` (removed/integrity), to 404 "proposal not found" | legacy: app/reviewer_api.py:494, app/intake/store.py:17 |
| 8 | Review decision POST is outside `OperationRequestBoundary`: no JSON content-type enforcement, no 10/min limit, no 4 KiB cap | legacy: app/reviewer_api.py:121 |
| 9 | `from app.api import RateLimit` imports the medical API module, which imports the MCP service and medical tools and builds its app at import time | legacy: app/reviewer_api.py:24, app/api.py:17-20, :274 |
| 10 | Misindented lines (valid Python, misleading) | legacy: app/reviewer_api.py:416, :420 |
| 11 | Google auth exists only if the overlay file is passed; recreating `reviewer-proxy` without it silently reverts to shared Basic Auth; nothing detects the drift | legacy: compose.reviewer-google.yaml:2, compose.yaml:268 |
| 12 | No per-person identity: actor is the compose-time host user; UI badge says "no sign-in" while auth is enforced | legacy: compose.yaml:233, reviewer-ui/src/main.tsx:350 |
| 13 | `main.tsx` is 543 lines: types, fetch, routing, queue, browse, detail, viewers, decision dialog in one component with ~20 `useState`s | legacy: reviewer-ui/src/main.tsx:148 |
| 14 | `/api/healthz` never checks the DB; no readiness endpoint; compose blocks start when postgres is unhealthy instead of the app degrading | legacy: app/reviewer_api.py:189, compose.yaml:256 |
| 15 | Deletion server-side "typed filename" check compares the filename to itself; the exact-typing check is UI-only (the SQL function may re-check — unverified) | legacy: app/document_deletion.py:50 |
| 16 | `Cache-Control: no-store` on hashed static assets; no SPA fallback for path routes | legacy: app/reviewer_api.py:182, :536 |
| 17 | Rate limits and semaphores are per process and global (one noisy client throttles everyone) | legacy: app/api.py:38 |
| 18 | `/api/stats/sleep/day` has no UI caller | legacy: app/reviewer_api.py:227 |
| 19 | Tracked nginx config hard-codes a LAN CIDR; target must template it | legacy: reviewer-proxy.conf:21 |
| 20 | Version strings disagree: backend `0.8.0`, `package.json` `0.1.0` | legacy: app/reviewer_api.py:27, reviewer-ui/package.json |
| 21 | Weight unit rule is a hard-coded range in code plus a DB CHECK constraint, not a setting | legacy: app/weight_stats.py:27, database/migrations/027_weight_unit_rule.sql:4 |

## 7. Proposed structure

### 7.1 Backend (`src/backend/web/`, proposed)

| Module | Contents |
|---|---|
| `app.py` | app factory, lifespan (no DB), router registration, SPA static mount with fallback, long-cache for hashed assets |
| `security/identity.py` | parse/verify proxy headers → `Identity(subject, method)`; `require(role)` dependency applied per router |
| `security/principals.py` | `access.principals` lookup + cache |
| `middleware.py` | Host/Origin checks, security headers, write boundary (JSON, size cap, per-identity limiter) for **all** non-GET routes |
| `errors.py` | one error envelope `{"error": code, "message": safe_text}`; mapping for psycopg (unavailable vs undefined table), conflicts, validation |
| `limits.py` | `RateLimit` moved here (shared with the medical API) so the web app no longer imports `app.api` |
| `db.py` | `reader_conn()` (read-only login) / `writer_conn()` chosen by role |
| `routers/system.py` | healthz, status, me |
| `routers/overview.py` | overview |
| `routers/clinical.py` | labs, documents (read) |
| `routers/wellbeing.py` | activity, sleep, weight, bp, heart-rate |
| `routers/profile.py` | profile, goals, time zone |
| `routers/admin_intake.py`, `admin_data.py`, `admin_ops.py`, `admin_access.py` | admin areas |

### 7.2 Frontend (`src/web/`, implemented)

Vite + React + TypeScript; `npm run build` writes `src/web/dist`, which the backend serves
through `HEALTH_STATIC_DIR` (SPA fallback, hashed `assets/` cached for a year). Decisions are in
§8 Web UI.

| Path | Contents |
|---|---|
| `src/app/` | `menu.ts` (the one menu table and the path-route table, pure), `router.tsx` (history router, `Link`, query helpers; carries `?subject=`), `App.tsx` (status gate, `/api/me`, "Database unavailable", "No access", "Sign-in problem"), `Shell.tsx` (sidebar from the menu filtered by role, top bar, subject switcher, schema notice, lazy pages), `context.ts` (session) |
| `src/api/` | `client.ts` (the single client: error envelope, subject parameter, global 401/503 events, 429 retry, `useApi`), `types.ts` (response shapes) |
| `src/features/overview/` | Overview |
| `src/features/clinical/{labs,documents,stats}/` | Lab results, Documents (+ detail), Clinical stats (planned) |
| `src/features/wellbeing/{activity,sleep,body}/` | Activity, Sleep (+ hypnogram and timing), Body (weight, composition, blood pressure, heart rate, SpO₂, manual entry); `shared.tsx` (period state, controls, source picker, flag hints) |
| `src/features/profile/` | Profile (view, edit, history, conflict handling) |
| `src/features/admin/{intake,data,operations,access}/` | Admin screens; `operations/JobRequestForm.tsx` shared by Data and Operations |
| `src/components/` | `States.tsx` (loading, empty, error, notice, badges, page header), `Chart.tsx` (SVG slot and sample charts), `Viewers.tsx` + `PdfViewer.tsx` (PDF, image, Markdown, text), `DatePicker.tsx`, `Dialog.tsx` |
| `src/lib/` | `time.ts` (windows, bounds, slots — the legacy `stats-time`), `format.ts` (decimal strings, durations, labels), `plot.ts`, `sleep-plot.ts` (legacy helpers adapted) |
| `tests/*.test.mjs` | node test runner over `lib/` and `app/menu.ts` (`npm test`) |
| `tests/web/` (repository) | `run_web_test.sh` (typecheck, unit tests, build, browser smoke), `seed.py` (synthetic database), `smoke.mjs` (Playwright), `screenshots/` |

## 8. Implementation decisions (core backend slice)

Decisions taken while implementing `src/backend/health_assist/` where this spec left the
choice open. Code references are to that package.

| # | Topic | Decision |
|---|---|---|
| 1 | Listener marker | Each nginx listener sends its own proxy token: `HEALTH_PROXY_TOKEN_FILE` (main/Google) and `HEALTH_LOCAL_PROXY_TOKEN_FILE` (local admin). `X-Health-Auth-Method: local` is accepted only with the local token, `google` only with the main token. Tokens are ≥32 characters and must differ; without the local token file, local sign-in is disabled (`web/identity.py`). |
| 2 | Identity errors | Missing, repeated, malformed headers and wrong tokens are 401 with codes `identity_missing`, `identity_duplicated`, `identity_malformed`, `proxy_token_invalid`. Identity is required on every `/api/*` path except `/api/healthz`; non-API (static) paths need none, since nginx gates them and the SPA is public code. |
| 3 | `/api/me` shape | `{identity, auth_method, role\|null, subject, subjects?}`: `identity` is the email or local user name, `subject` the data subject key the caller sees, `subjects` (admins only) every subject for the switcher. Replaces the `display` field of §4.3. |
| 4 | Subject parameter | Admin: `?subject=` absent → default subject; unknown key → 404 `subject_not_found` (no silent fallback to the default); malformed → 422. User/reader: their own key is accepted, any other → 403 `subject_forbidden`. |
| 5 | No role | Unknown identity on a role route → 403 `no_access`; insufficient role → 403 `forbidden`. Google lookups while the database is unreachable → 503 `database_unavailable` (`/api/me` answers `role: null`); with the schema absent nobody but the local admin has a role. |
| 6 | Limits | Per-identity sliding windows: 600 reads/min (GET/HEAD) and 30 writes/min (other methods), 429 `rate_limited` with `Retry-After: 60`; no concurrency semaphore. Writes: POST/PUT/PATCH need `application/json` (415), body ≤ 8 KiB (413). All configurable. |
| 7 | Unsupported method | A known API path with an unsupported method reaches the static mount and gets a 404 `not_found` envelope (not 405). |
| 8 | Dev identity | `HEALTH_DEV_IDENTITY` is refused at start unless `HEALTH_BIND_HOST` is loopback, and also per request when the connection's local address is a non-loopback IP (e.g. uvicorn started by hand on `0.0.0.0`). |
| 9 | Origins | `HEALTH_ALLOWED_ORIGINS` empty means `http://` and `https://` of each allowed host. Host entries without a port match any port. |
| 10 | Static caching | `assets/*` (hashed) `public, max-age=31536000, immutable`; other files `no-cache`; `index.html`, the SPA fallback and all API responses `no-store`. A missing `assets/*` file is 404, not `index.html`. |
| 11 | Principal cache | Default 30 s, configurable 0–60 s. |
| 12 | Status check | `/api/status` opens one direct (unpooled) connection as `health_web_read` per call, so a dead server is detected at once; not cached. The web app refuses to start without the schema files, which define the expected version. |
| 13 | Errors | Statement errors with SQLSTATE `42P01`/`3F000` that a route does not handle itself → 409 `schema_not_initialized`; other database statement errors and unexpected exceptions → 500 `internal_error`. Unexpected exceptions are logged by type only (traceback at DEBUG). |
| 14 | Secrets | Environment variables named `HEALTH_*_PASSWORD`, `_TOKEN` or `_SECRET` are refused. File modes of password/token files are not enforced (container secret mounts are often world-readable); `config show` flags open modes. |
| 15 | CLI logins | `subjects`/`access` `list` use `health_web_read`; changes use `health_web_write` (the same grants as the web app); `db` and `bundle export`/`load` use `health_migrator`, and the bundle commands take unset connection options from `HEALTH_DB_*`. The audit actor is `local:<os user>`. |
| 16 | Extra commands | `web serve` (uvicorn with the configured bind address, so the dev-identity check sees the real bind) and `docs config` (generates `docs/configuration.md`). |
| 17 | Migration runner | Holds session advisory lock 72419301 (`ops.lock_ids` 'migrations'); refuses a database that has schema `health` but no `health.schema_migrations`; refuses applied versions that have no file. |

### Profile

Decisions for the profile slice (`health_assist/profile.py`, `web/routers/profile.py`,
`cli/cmd_profile.py`). Writes use the baseline functions `profile.add_entry`,
`add_activity_goals` and `health.update_subject`.

**Muscle mass removed (clinical slice).** Muscle mass is a body measurement, not a profile
attribute (wellbeing.md §8). `src/db/schema/003_profile_without_muscle_mass.sql` drops
`profile.muscle_mass_entries`, `profile.add_muscle_mass()` (its grant goes with it) and the
`profile_muscle_mass` lock id; it refuses to run while the table holds rows. The
`/api/profile/muscle-mass` routes (now 404), the `muscle_mass` part of `GET /api/profile`,
`table=muscle_mass` of the history (now 422) and `profile set-muscle-mass` are gone. Bundles:
see bundle.md §4. Rows #1, #2, #7, #9 and #12 below are amended accordingly.

| # | Topic | Decision |
|---|---|---|
| 1 | Routes | `GET /api/profile`, `GET /api/profile/history`, `GET /api/profile/activity-goals` need `reader`; `POST /api/profile/entries`, `POST /api/profile/activity-goals`, `PUT /api/profile/timezone` need `user`. All are subject-scoped by §8 #4 (admins `?subject=`); bodies forbid unknown fields and never carry subject or actor. Reads use `health_web_read`, writes `health_web_write`. |
| 2 | `GET /api/profile` | `{subject, display_name, is_default, home_timezone, today, revision, birth_date, height, activity_goals}`. `birth_date` = `{value, age_years, revision, recorded_at, recorded_by}`, `height` = `{height_cm, effective_date, revision, recorded_at, recorded_by}`; each is `null` when never set, and its value is `null` when cleared. `revision` is the expected revision for `/entries`; goals carry their own. The legacy `before`/`entries` paging moved to `/history`. |
| 3 | Today and age | "Today" is the date in the subject's home time zone, computed by the database (`now() AT TIME ZONE home_timezone`). Height is the entry with the greatest `effective_date ≤ today`, ties to the newest revision. Age is completed years; a 29 February birthday is reached on 1 March in non-leap years; a birth date after today gives `age_years: null`. The write functions still bound dates by the database's `CURRENT_DATE`. |
| 4 | Entries body | Discriminated by `kind`: `{kind:'birth_date', birth_date, expected_revision}` or `{kind:'height', height_cm, effective_date, expected_revision}`. Clearing is an explicit `null` value (the key is required), so an omitted field never clears. Dates are `YYYY-MM-DD` strings only. |
| 5 | Validation split | Malformed input (types, unknown fields, impossible dates, NaN, integers outside 32 bits) → 422 `invalid_request`. Well-formed values the database function rejects (ranges, future dates, more than 2 decimals, kind combination) → 400 `invalid_profile_entry`, so the ranges live only in SQL. |
| 6 | Conflict | 409 `{"error":"profile_conflict","message":…,"revision":<current>}`; the error envelope may carry extra safe fields (`ApiError(extra=…)`). Saved → `{"status":"saved","revision":n}`. |
| 7 | Muscle mass | Removed by migration 003 (see above). |
| 8 | Goals | Defaults (230 kcal, 10000 steps) are defined once, in `profile.DEFAULT_ACTIVITY_GOALS`; `is_default` is true when the subject has no goal entry. |
| 9 | History | `GET /api/profile/history?table=entries\|activity_goals&before=&limit=` (default `entries`, limit 1–100, default 50): `{table, revision, items, next_cursor}`, newest first; `next_cursor` is the `before` of the next page, `null` on the last. Revisions of different tables are separate sequences, so they are not merged. |
| 10 | Time zone | `PUT /api/profile/timezone {home_timezone}` → the subject row; unknown names → 400 `invalid_timezone` (checked by `health.update_subject` against `pg_timezone_names`). Not revisioned (last write wins). It does **not** queue a wellbeing refresh yet (wellbeing.md §4): there is no worker, and `subjects set-timezone` behaves the same; the job request can be added when the refresh worker exists. |
| 11 | Empty schema | Reads answer their normal shape with no subject, revision 0 and the default goals; writes → 409 `schema_not_initialized`. |
| 12 | CLI | `profile show\|history\|set-birth-date\|set-height\|clear-height\|set-goals\|set-timezone`, `--subject` defaulting to the default subject, actor `local:<os user>`. Writes take `--expected-revision`; without it the current revision is read first and printed, so the write applies to whatever is current. Conflicts and invalid values exit 1 and save nothing. Dates default to the database's `CURRENT_DATE`. |

### Admin

Decisions for the admin slice (`health_assist/{operations,jobs,validation,deletion,access,intake}.py`,
`web/routers/admin_{ops,data,access,intake}.py`, CLI groups `jobs`, `documents`, `intake`, plus
`db check` and `access events`). Schema change: `src/db/schema/002_admin_jobs.sql`.

| # | Topic | Decision |
|---|---|---|
| 1 | Roles | Every `/api/admin/*` route requires `admin` (checked once per router; a unit test enumerates every admin route and asserts user, reader and unknown identities get 403). Data that belongs to a subject (deletion, intake) is scoped by §8 #4: `?subject=` or the default subject; another subject's row is 404. Reads use `health_web_read`; writes and the principal audit use `health_web_write`. |
| 2 | System status | `GET /api/admin/system-status` → `{app_version, database:{state, server_version, schema_version, latest_schema_file}, migrations:{applied, pending, changed, unknown}, jobs:{active, queue_limit, worker_running, kinds}, backup}`. Always 200 for admins: with the database down `state` is `unavailable` and `migrations`/`jobs` are null (only the local admin can reach it then). `worker_running` = some session holds the `ops_worker` advisory lock (`pg_locks`). `backup` (005) = `{status, last_backup_at, file_name, size_bytes, sha256, last_attempt_at, last_result, last_error}` from `ops.backups`: `status` is `ok` (latest attempt succeeded), `failed` (latest attempt failed; the last good backup is still reported) or `never`; `unknown` with a `note` when the database is unavailable, the schema is empty or `ops.backups` is missing. |
| 3 | Job requests | `POST /api/admin/jobs {kind, params, reason 5–500, confirmed:true, request_id}`; kinds `database_check`, `validate_clinical`, `refresh_wellbeing` (`import_clinical` is not requestable). The subject comes only from `?subject=`: `database_check` takes none (400), `validate_clinical` without one checks every subject, `refresh_wellbeing` without one uses the default subject. New → 202, identical repeat of the same `request_id` → 200 with the existing job, same id with other content → 409 `request_conflict`, ≥4 queued/running → 409 `queue_full`, function rejects → 400 `invalid_job_request`. |
| 4 | Jobs list/detail/cancel | `GET /api/admin/jobs?before=<job id>&limit=1–100 (25)` → `{items, next_cursor}` newest first; `GET /api/admin/jobs/{id}` → `{job, result, events≤100, events_truncated}`. `POST …/{id}/cancel {reason}`: unknown → 404 `job_not_found`, not queued → 409 `job_not_cancellable`. |
| 5 | Worker | `health_assist/jobs.py`: registry `{kind: handler}`; runs as `health_stats_writer` holding the session lock `ops_worker` on a control connection, recovers interrupted jobs when it takes the lock, claims with `ops.start_next_job`, runs the handler on a separate connection (10 min statement timeout), then `ops.record_job_result` + `ops.finish_job` in one transaction. Handler exceptions fail the job with `operation_failed` (type name only stored/logged); a kind without a handler fails with `not_implemented`. Actor `worker:<host name>`. `jobs worker` polls every `HEALTH_WORKER_POLL_SECONDS` (default 5), waits out a held lock or a lost connection, and stops after the current job on SIGTERM/SIGINT. `jobs run-next` exits 1 when busy or when the job failed. |
| 6 | Handlers | `database_check`: login, server version, database state and row counts; fails `validation_failed` unless the schema is current. `validate_clinical`: `validation.py`; fails `validation_failed` when any check fails, with the report as result. `refresh_wellbeing`: implemented by the Wellbeing slice (Wellbeing #12 below; it failed `not_implemented` before). |
| 7 | Validation | Generic checks only, each as an explicit result (no `assert`, no expected counts, metric or document names): observation provenance, observation domain = cited file domain, reviewed clinical observations have no instant/time zone/epoch, day-precision clinical values have a date and no instant, reviewed record types, `exact_observations` equals its rule and every row has a unit, 64-hex hashes, deletion receipts consistent with document, source file and upload hash. Each check reports `violations` and up to 5 example row ids, never contents. `db check [--subject] [--json]` runs them read-only as `health_web_read` (exit 1 on failure). |
| 8 | Job results | New table `ops.job_results (job_id, result jsonb ≤64 KiB, recorded_by, recorded_at)` written only through `ops.record_job_result()` while the job is running. Not carried in bundles (history of results is lost on restore; job rows and events are carried). |
| 9 | Error codes | `ops.jobs.error_code` also allows `not_implemented` and `validation_failed` (`002`, replacing the 001 CHECK and `ops.finish_job` with the same signature). |
| 10 | Deletion | `GET /api/admin/documents/{id}/deletion` → `{document_id, subject, filename, source_sha256, upload_id, revision, proposal_sha256, accepted, can_delete, protected_reason, protected_message, affected_mapped_results, deletion_mode}`; `protected_reason` ∈ `not_intake_upload` (e.g. bundle-imported), `not_clinical_reviewed`, `not_intake_path`, `has_source_records`. `POST …/delete {source_sha256, revision, proposal_sha256, accepted, filename, reason 5–500, confirmed:true}`: the server re-reads the plan and compares the typed filename with the **stored** filename (fixes legacy #15) → 400 `filename_mismatch`; protected → 409 `document_protected` with `protected_reason`; stale snapshot → 409 `deletion_conflict`; then `health.delete_filed_document()` re-checks everything under the clinical filing lock. The legacy second lock (assay review) is not taken: no assay write path exists yet. |
| 11 | Principals | `GET /api/admin/access/principals?include_disabled=`; `POST {identity, role, subject_key?, auth_method:'google'}` → 201, existing identity → 409 `principal_exists` (change it with PATCH); `PATCH /{id}` with any of `role, subject_key, enabled`: becoming admin clears the subject, admin → user/reader needs `subject_key` (400 `invalid_principal`); an admin cannot change their own principal (409 `own_principal`; the local admin is the recovery path). No DELETE: disable instead. After a change the process's principal cache is cleared; other processes follow within the cache time. `GET /api/admin/access/events?principal=&before=&limit≤200` reads the audit with `health_web_write` (the only web login with SELECT on `principal_events`). |
| 12 | Subjects | `POST /api/admin/subjects {subject_key, display_name, home_timezone='UTC'}` → 201 (409 `subject_exists`, 400 `invalid_subject`), `PATCH /api/admin/subjects/{key} {display_name?, home_timezone?}`, `POST /api/admin/subjects/{key}/default` (JSON body `{}`); unknown key → 404 `subject_not_found`. A time-zone change does not queue a wellbeing refresh yet (Profile #10). |
| 13 | Intake (read-only) | `GET /api/admin/intake/queue` (legacy filters: `start,end,query≤200,kind,limit 1–100,offset 0–100000`; malformed proposal dates fall back to the receive date instead of failing), `GET /api/admin/intake/documents/{uuid}` (metadata without page text, latest proposal with payload, decisions, review intents without Telegram ids), `GET …/original` (bytes after the SHA-256 check, `inline`, stored media type). Deleted upload → 410 `document_deleted`; hash mismatch → 409 `integrity_failed`. Proposal hashes are reported as stored with `hash_verified:false` (re-hashing needs the rebuilt intake's model). No decision endpoint: legacy decision paths are 404. |
| 14 | Bundles | `002` changes no column of a carried table, so `bundle export` accepts a database at `001_baseline` + `002_admin_jobs` and still writes a `001_baseline` bundle (`bundle/archive.py` `LAYOUT_COMPATIBLE_MIGRATIONS`). A later migration that changes carried columns must not be listed there; a unit test forces the decision for every new schema file. |

### Clinical

Decisions for the clinical slice (`health_assist/clinical.py`, `web/routers/clinical.py`,
`web/routers/overview.py`, CLI `clinical` group and `documents search|show`). The agent API
is described in [clinical.md](clinical.md) §7.5. Schema change: only
`003_profile_without_muscle_mass.sql` (Profile above); the reads use the baseline grants.

| # | Topic | Decision |
|---|---|---|
| 1 | Routes | `GET /api/overview`, `GET /api/clinical/labs`, `…/labs/{metric}/history`, `…/labs/{metric}/summary`, `GET /api/clinical/documents`, `…/documents/{id}`, `…/documents/{id}/original` need `reader` (user and admin included), are subject-scoped by §8 #4 and read as `health_web_read`. There are no clinical write routes. The legacy `/api/browse/*` paths are not served. |
| 2 | Values | Returned as stored: `value_num` and every aggregate (`minimum`, `maximum`, `sample_mean`) are decimal **strings** (exact `NUMERIC` text, never floats); unit, qualifier, `value_text` and `reference_text` are verbatim. Nothing is converted, and rows with different units are never merged. |
| 3 | Sources | Observations of reviewed documents carry `source: "reviewed_document"`; mapped intake lab results (`assay.active_applications`) carry `source: "intake_assay"` and are always in a separate list (`assay_items`), never pooled with observations. |
| 4 | Coverage | `GET /api/clinical/labs` → `{items, assay_items}`. `items`: clinical observations grouped by `metric, unit, unit_status, origin, qualifier` with `count, first_date, last_date`. `assay_items`: verified mapped results grouped by canonical metric and unit (`metric, unit, count, first_date, last_date`). Estimates, reporting limits and unverified units are their own groups. |
| 5 | History | `?start&end` (inclusive `YYYY-MM-DD` on `collection_date`), `limit` 1–100 (100), `include_unverified` (false) → `{metric, include_unverified, items, assay_items}`. `items` are the full preferred observation rows (every column, including `flags`, `time_precision`, `collection_local`) newest first, each with up to 20 `citations {path, sha256, record_key, type_code}`; without `include_unverified` only `quality_status='valid'` and `unit_status='confirmed'`. `assay_items` uses the same range and limit. `start > end` → 400 `invalid_filter`. |
| 6 | Summary | `→ {metric, statistic:'sample_mean_not_time_weighted', items, excluded_count}`: per unit from `health.exact_observations` only (so estimates, `<`/`>` bounds, unverified units/quality and text-only values never enter a mean), with up to 20 citations and `citations_truncated`; `excluded_count` = the metric's clinical observations in the range that are not eligible. |
| 7 | Assay verification | Mapped results are re-verified on every read, as the legacy tooling did: the result and the mapping's evidence result are re-fingerprinted (SHA-256 of the canonical JSON snapshot, same fields and encoding as legacy `app/assays.py`, so carried fingerprints verify) and the mapping context must equal the result exactly (null is not a wildcard). Drifted or deleted bindings are dropped silently. Scoped by the result's subject. |
| 8 | Document list | `?query` (≤200, case-insensitive over filename, path and text), `kind`, `start,end` (on the display date), `limit` 1–100 (50), `offset` 0–100000 → `{items, limit, offset, next_offset}`. Item: `document_id, path, filename, source_sha256, kind, updated_at, imported_at, display_date, record_count, observation_count, origin` (`bundle_import`\|`intake_upload`). Display date: newest record date of the source file, else the accepted proposal's `document_date`, else the import date. |
| 9 | Document detail | `?offset` 0–1e6, `limit` 1–8000 (8000) → metadata, `text, total_chars, offset, next_offset, truncated`, `trust_note`, `observations` (≤500, linked through the records of the document's own source file, with qualifier, unit, unit status, origin, quality and reference text; `observations_truncated`), `accepted_proposal` (intake-filed documents: `upload_id, revision, proposal_sha256, payload, laboratory_results, medication_orders`, else null) and `original` (`{source:'intake_upload'\|'evidence_file', media_type}` or null when none can be served). |
| 10 | Originals | Filed from an intake upload: the stored bytes after the SHA-256 check (mismatch → 409 `integrity_failed`). Bundle-imported: the document's own source file `HEALTH_DOCUMENTS_DIR/<source_files.path>` (the directory `bundle load --files-out` wrote). The stored path must be relative and clean (no absolute path, drive, backslash, empty/`.`/`..` segment, control character) and is opened one component at a time with `O_NOFOLLOW`, so symlinks are never followed. Missing file, unsafe path, symlink or no directory configured → 404 `original_unavailable`; present but size or SHA-256 differs from `health.source_files` → 409 `integrity_failed` (decided: a changed evidence file is a tamper signal, reported like a changed upload, not as "unavailable"). Media type by suffix (`.pdf`, `.png`, `.jpg/.jpeg`, `.md`, `.txt`) served `inline`; any other suffix as an `application/octet-stream` attachment. Headers `X-Health-Source-Sha256` and `X-Health-Original-Source`. Files larger than 64 MiB are not served. |
| 11 | Deleted documents | A deletion receipt matching the document (`filed_document_id`) or its source file hides it from the list, detail, original, overview, agent search and excerpts (404 `document_not_found` / empty result). |
| 12 | Overview contract | `GET /api/overview` → `{subject, clinical:{latest_labs, recent_documents}, wellbeing:{available:false}}`, also on an empty schema (`subject: null`, empty lists). `latest_labs` (≤12): per metric and unit the newest preferred, valid, confirmed-unit clinical value with any qualifier, `{id, metric, value_num, value_text, qualifier, unit, origin, reference_text, date, time_precision, domain:'clinical', source:'reviewed_document'}`, newest first. `recent_documents` (≤5): `{document_id, filename, kind, date, imported_at, domain:'clinical', source:'bundle_import'\|'intake_upload'}`. The Wellbeing slice replaced `wellbeing:{available:false}` with its own object (Wellbeing #11; it keeps the `available` flag). |
| 13 | Empty schema | Lab and list reads answer their normal shape with empty lists; document detail and original answer 404 `document_not_found`. |
| 14 | CLI | `clinical coverage\|history METRIC\|summary METRIC` and `documents search\|show ID` (the read commands join the existing `documents` group so all document commands sit together), all `health_web_read`, read-only, `--subject` (default subject) and `--json`. They print values as stored and list mapped intake results separately. |
| 15 | Bundles and 003 | `003` removes a carried table, so it is not layout-compatible; it is listed in `TABLE_REMOVING_MIGRATIONS` instead (bundle.md §4) and the tripwire test now requires every schema file to be in one of the two lists. |

### Wellbeing

Decisions for the wellbeing slice (`health_assist/wellbeing/`, `web/routers/wellbeing.py`,
`web/routers/overview.py`, `jobs.refresh_wellbeing`, CLI group `stats`). Schema change:
`src/db/schema/004_wellbeing.sql`. Derivation rules and method versions are in
[wellbeing.md](wellbeing.md) §9.

| # | Topic | Decision |
|---|---|---|
| 1 | Routes | Reads under `/api/wellbeing` need `reader` and use `health_web_read`: `sleep/{series,graph,timing,evidence}`, `weight/{series,day}`, `body/{series,latest}`, `bp/{series,day}`, `heart-rate/{series,day}`, `spo2/{series,day}`, `activity/{series,day,workout,workout-heart-rate}` and `{metric}/view`. `POST /api/wellbeing/body/measurements` needs `user` and uses `health_web_write`. All are subject-scoped by §8 #4; the body never carries the subject. The legacy `/api/stats/*` paths and `/api/stats/sleep/day` are not served; `/api/stats/weight/muscle-mass` is replaced by body measurements. |
| 2 | Parameters | Legacy parameters and caps: `start` inclusive, `end` **exclusive** (as the legacy UI computes periods), 1–3661 days, ≤400 buckets, `resolution day\|week\|month` (activity also `hour`, exactly one day; sleep timing ≤7 days). Invalid ranges → 400 `invalid_range`; malformed values → 422. Day reads without data answer their shape with `summary: null`; unknown sleep intervals and workouts → 404 `interval_not_found` / `workout_not_found`. |
| 3 | Values | Decimals are strings (exact NUMERIC text), as in the Clinical slice; durations are integer milliseconds. Every series response names the `method`, the `unit`, the `sources` and the `selected_source`. |
| 4 | Sources | `sources` lists the metric's series of the subject (≤100): `source_key`, device/source codes, `first_day`/`last_day` over the whole history and `rows` in the requested range (all from index lookups; a loose index scan finds the keys). `source` may be a 64-hex key or `auto`. |
| 5 | Auto source | Without `source`, one series answers as itself; several answer as `selected_source: "auto"`: per day the source with the most data that day (sleep: most recorded stage time; weight, heart rate, SpO₂: most samples; blood pressure: most readings; activity: a value present, then the largest value; body measurements: most entries; ties: lowest key). Buckets aggregate the chosen day rows and carry `source_key` (the source that supplied most of the bucket's days) and `mixed_sources`. Day reads with `auto`/no source use the day's best source by the same rule and return its `source_key`. |
| 6 | Bucket values | Sleep: means per observed day. Weight and body measurements: the latest recorded day of the bucket (`value_num`, `latest_day`) plus `minimum`/`maximum`. Blood pressure: the latest reading (with its category), count, extremes and means. Heart rate and SpO₂: min, max, unweighted sample mean, samples. Activity: total, average, observed and unavailable days. |
| 7 | Chart view | `GET /api/wellbeing/{metric}/view?window=day\|week\|month\|year\|3y\|10y&anchor=` (metric `sleep`, `weight`, `bp`, `heart-rate`, `spo2`, `activity` with `activity_metric`, `body` with `measurement`) returns in one response the window bounds (UTC calendar, as `stats-time.ts`), the series at the window's resolution (wellbeing.md §3.7), sources, `extent`, goals or the BP reference, and the window extras: sleep Day graph + 7-day timing, Week timing, Month/Year previous period; weight Day 10-year lookback at month resolution + day detail; heart rate/SpO₂ Day samples; activity Day hours + day detail. Blood pressure has no Day view (400 `window_not_supported`). |
| 8 | Weight day | BMI = weight of the day / (height in effect that day)², one decimal, from the profile height with the greatest `effective_date ≤ day` (newest revision); the CDC adult category needs a birth date and age ≥ 20 that day (`bmi_unavailable`: `height_required`, `category_needs_birth_date`, `category_needs_age_20`). The change is relative to the previous recorded day of the same series. Samples are paged by observation id (≤100); citations ≤20. |
| 9 | Blood pressure | One threshold table (`wellbeing/reference.py`) drives both the category and the chart bands; Severe is **>180 or >120**, so exactly 180/120 is Stage 2 in both (legacy defect #14). Policy `aha-adult-2025-08-14-low-indicator-v2`. The day read returns all readings of the day (paged by pair key), the current reading and the four all-history extremes. |
| 10 | Manual entry | `POST /api/wellbeing/body/measurements {measurement, day, value}` (`body_weight`, `body_composition.fat_percentage`, `.muscle_mass`, `.total_body_water_percentage`) calls `wellbeing.add_body_measurement()` (004) with the actor `google:<email>`/`local:<name>`. Out-of-range values (kg 0–1000, % 0–100), more than 2 decimals or days after tomorrow → 400 `invalid_measurement`. A body-weight entry also queues a `refresh_wellbeing` job (metric weight, that day) in the same transaction (savepoint); a full queue does not fail the entry (`refresh.queued: false, reason: "queue_full"`). Response `{status, observation_id, metric, unit, day, value, entered_at, entered_by, refresh}`. |
| 11 | Overview | `wellbeing` = `{available, today, weight, blood_pressure, sleep, activity:{goals, today, yesterday}, resting_heart_rate, spo2, body}`; each value has `date`, `source_key`, `source` (ingest source) and `domain: "wellbeing"`; weight adds BMI and category, blood pressure its category, activity the goals per ring. Absent values are `null` and `available` is false when nothing is present, so the keys never change (Clinical #12 amended). |
| 12 | Refresh | `jobs.refresh_wellbeing` and `stats refresh` call `wellbeing.refresh.refresh(conn, subject, metric, start, end)` as `health_stats_writer`: metric `all\|sleep\|weight\|blood_pressure\|heart_rate\|spo2`, inclusive range or the full history (input observations plus existing derived rows, so stale rows go too). Per metric: session advisory lock from `ops.lock_ids`, batches of 31 days that halve while the input count exceeds the metric's soft cap (a single day is always processed) and grow after small batches, one committed transaction per batch that deletes every derived row of the batch's days whatever its method and inserts the new rows. Bad requests fail the job with `validation_failed`. The job result and `stats refresh` report per metric: method, range, batches, inputs, rows written/deleted, excluded inputs by reason, flag counts. `stats status` lists rows, first/last day, methods and last refresh per derived table. |
| 13 | Time zone changes | Still do not queue a refresh (Profile #10): run `stats refresh` after changing a home time zone. |
| 14 | Performance | 004 replaces the method-led series indexes by `(subject_key, source_key, day)` (reads no longer filter by method) and adds `bp_latest`, `bp_source_time`, activity hour and workout day indexes. A test fills every derived table with ~219k synthetic rows (20 subjects × 3 sources × 10 years) and checks that the EXPLAIN of every series, auto-series and sources query (day/week/month) and the activity hour read has no sequential scan of the table. Statement timeout per read: 5 s. |
| 15 | Bundles and 004 | 004 widens `ingest_source` CHECKs (`manual_entry`), adds indexes and derived (not carried) tables, so it is layout-compatible (`LAYOUT_COMPATIBLE_MIGRATIONS`). A bundle holding manual entries loads only into a database at 004 or later. Derived tables (now also `resting_heart_rate_days`, `spo2_*`) are rebuilt by a refresh after a load. |
| 16 | Sleep timing and coverage (wellbeing.md §10) | Migration `006_sleep_coverage` adds `sleep_onset_at`, `final_wake_at`, `stage_coverage`, `main_session` and `utc_offset_minutes` to `wellbeing.sleep_days` (the last two beyond §10: the stored main-session ordinal lets UI and API agree without recomputing, and the stored offset gives every read the night's clock without joining sessions) and the flags `low_coverage`, `inputs_discarded`; method `sleep-v6`. It changes only a derived, never carried table, so it is layout-compatible for bundles. Reads (`sleep/graph`, `sleep/series`, `sleep/view`, overview `sleep`): instants as ISO with the night's offset plus `*_local` `HH:MM`, `asleep_span_ms`, `stage_coverage` (exact text, one decimal, truncated), `flag_reasons`; graph summary `in_bed_{start,end}_{at,local}` and `main_session` from the stored ordinal (computed only for rows of older methods); buckets `mean_asleep_span_ms`, `mean_stage_coverage`, `min_stage_coverage`, `low_coverage_days`, `inputs_discarded_days`, onset/final wake only when the bucket holds one night; the `partial` bucket field is gone. The agent API has no sleep tool and is unchanged. |

### Web UI

Decisions for the web UI slice (`src/web/`, `tests/web/`). The app talks only to the routes
above; it adds no backend endpoint.

| # | Topic | Decision |
|---|---|---|
| 1 | Stack | Vite 8, React 19, TypeScript 7 at the legacy pins; `lucide-react` icons, `react-pdf` (pdf.js worker bundled, served from `'self'`), `react-markdown` + `remark-gfm` (raw HTML skipped, images and links rendered as text). No router or state library: a ~90-line history router and `useApi` cover the screens. Charts are hand-written SVG (`components/Chart.tsx`) on the legacy plot helpers; nothing is fetched from another origin, so the backend CSP stays unchanged (React sets `style` through the CSSOM, which `style-src 'self'` allows). |
| 2 | Routes | Path routes of §4.2 plus `/wellbeing/body/{weight,composition,blood-pressure,heart-rate,spo2}` (`/wellbeing/body` = weight) and `/admin/operations/jobs/:id`, `/admin/intake/:id`, `/clinical/documents/:id`, `/clinical/labs/:metric`. View state is in the query: `window` (`day`…`10y`), `anchor`, `source`, `metric` (activity), `measurement` (composition), `unverified=1` (labs), filters and `offset` (lists). Invalid values fall back to defaults. Unknown paths show "Page not found"; a route above the caller's role shows "Not available for your role" without calling the API. |
| 3 | Menu | One table (`app/menu.ts`) holds id, label, path, group, section and minimum role; the sidebar and the route guard both read it, and a unit test checks every menu path is a route and admin items need admin. Clinical stats carries a "planned" mark. |
| 4 | Start-up gate | `/api/status` first: `unavailable` (or the server not answering) → full-page "Database unavailable" / "Server unreachable" without menu, retrying after 2, 4, 8, 15, then every 30 s, with "Retry now". `schema_empty`/`schema_outdated` → the normal shell with a notice; admins see the exact state and schema version and the `db migrate` hint, others a generic sentence. Then `/api/me`: role `null` → "No access" naming the identity and sign-in method. A `401` anywhere → "Sign-in problem" with the code; a `503 database_unavailable` from any call re-checks the status (and so switches to the unavailable page). |
| 5 | API client | One module (`api/client.ts`): JSON only, `cache: no-store`, reads the error envelope (`error`, `message`, extra fields such as the conflict `revision`), never parses a non-JSON body; network failures become `network_error`. GETs answered `429` are retried twice (1.5 s, 3 s). `schema_not_initialized` (409) on a read renders as an empty state, not an error. |
| 6 | Subjects | Admins: the top-bar switcher writes `?subject=` (omitted for the default subject); every in-app link and every API call carries it (`apiUrl`), so reloads and shared links keep the subject. Switching on a detail route (a document, a lab metric) goes to its list, because ids belong to a subject. An unknown `?subject=` shows a notice instead of calling the API. Users and readers never send a subject. The subject's home time zone (from `/api/me` or `/api/subjects`) labels instants that carry no offset (heart-rate and SpO₂ samples). |
| 7 | Roles in the UI | Write controls are rendered only for `user`/`admin` (manual body measurement, profile forms); readers see "View only". This is cosmetic: the smoke test posts as a reader and expects `403`. |
| 8 | Numbers | API decimals stay strings: they are rounded as text (`lib/format.ts` `roundDecimal`, half away from zero, trailing zeros dropped) and grouped for display; floats are used only for chart geometry and for derived means shown in charts' summaries (sleep, interruptions). Lab values, units, qualifiers and reference text are shown exactly as stored. |
| 9 | Wellbeing screens | One `/{metric}/view` request per chart. Default windows: Activity and Sleep week, Weight month, Body composition year, Blood pressure month (no Day), Heart rate Day, SpO₂ week; the anchor defaults to the browser's date. Source picker: "Automatic (best source per day)" (the default when there are several; shows the backend's `auto_rule`) or one series; buckets name their source and are marked "mixed sources". Flags appear as chips and a collapsible count; they never hide values (sleep bars and rows with `low_coverage` or `inputs_discarded` are drawn faded, #20). Selecting a bar opens its day (or zooms a week/month). Sleep Day shows the night's timing and coverage (#20) and the hypnogram of the backend's main session (legacy `nightView`, "include naps" widens it), stage totals with the unrecorded gap, and the 7 nights before; Week and Day show the timing chart; Month and Year the previous-period comparison (observed-night means, missing nights are not zero). Blood pressure draws one bar per bucket (§9, #17) on systolic category bands from the backend's reference table and lists all readings of the selected day (`/bp/day`) with category, pulse and the source's all-time extremes. Weight Day shows BMI, its category or the reason it is unavailable, the height used and the change. |
| 10 | Manual entry | Body measurement form (user+) on Weight and Body composition: measurement, day (≤ today), value with at most two decimals sent as a string; the success notice says whether the weight refresh was queued (`refresh.queued`) or the queue was full. |
| 11 | Profile | Every write sends the revision that was read (`expected_revision`; goals their own). A `409 profile_conflict` shows "Someone else changed this profile" with a Reload button that re-reads the profile and history; nothing is retried automatically. A time-zone change reminds that a wellbeing refresh is needed (Profile #10). History is paged per table. |
| 12 | Clinical screens | Lab results: the metric list groups coverage rows per metric (units, counts, last date, intake count) with a client-side search; the detail shows a trend per unit of exact measured values only (`=` qualifier, origin `clinical`; bounds, estimates and text results stay in the table), the table of reviewed values (qualifier, unit with an "unverified" badge, reference text as printed, origin/quality badges, citation file) and, separately captioned "intake assay", the mapped results; unverified units/quality are hidden unless `unverified=1`. The per-unit summary repeats the backend's exclusion rule. Documents: filters and paging in the URL; the detail shows the original (PDF pages, image, Markdown in 30 000-character sections with a source-text toggle) or the stored text paged by 8 000 characters, the linked values and the accepted proposal's results. |
| 13 | Admin screens | Intake is read-only (queue with filters, detail with original, proposal payload and decisions). Data: job requests (`refresh_wellbeing` with metric and optional range, `validate_clinical`) for the selected subject, and deletion: plan → protected documents show the backend's reason; deletable ones need the exact filename typed (the button stays disabled otherwise; the server compares again), a reason and a confirmation. Operations: status tiles (database, schema, migrations, worker, backups "not configured", app version), job request form (all requestable kinds; `database_check` is sent without a subject), job history with cursor paging, job detail with audit events, result JSON and cancel (queued only, reason required). Access: principals with grant, edit (role, subject, enabled) and their audit (filterable by principal); subjects with create, rename/time zone and "make default"; the switcher list refreshes after a change. Every request id is a fresh `crypto.randomUUID()`. |
| 14 | Accessibility | Skip link; the sidebar is a labelled `nav`, current item `aria-current="page"`; below 900 px it is an off-canvas drawer (Escape closes, focus moves in). Dialogs use the native `<dialog>` (focus trap, Escape, focus returns). Charts are one focusable element each: arrow keys move between periods, Enter opens one, and a live region reads the value; every chart has a table or a readout with the same numbers. Visible focus ring; forms use labels; `prefers-reduced-motion` stops the spinner. |
| 15 | Layout | Light theme from the legacy stylesheet's variables (pine sidebar, white cards); grids collapse to one column; tables scroll horizontally; checked at 1366 px and 390 px. |
| 16 | Tests | `npm test` (node test runner, `--experimental-strip-types`) covers the pure helpers and the menu/route table; `npm run typecheck`. `tests/web/run_web_test.sh` adds the build and a Playwright smoke against the real backend: `tests/web/seed.py` creates a throwaway database from the backend test fixtures (clinical and wellbeing seeds, one principal per role: admin; user → `default`; reader → `alex`, mostly empty) plus 120 invented days of device data, runs `stats refresh` and two jobs; seven `web serve` processes use `HEALTH_DEV_IDENTITY` (local admin, the three principals, an unknown account, a closed database port, an empty database). Every route is visited per role (desktop, and 390 px for admin and user): no console errors, no failed API call, no screen left loading, no error banner, exactly the role's menu items. Interactions: phone menu, reader write → 403, a manual measurement, a forced profile conflict, the deletion dialog with a wrong filename, the access editor. `HEALTH_WEB_SCREENSHOTS=1` stores the screenshots in `tests/web/screenshots/` (synthetic data). The seed stores weight with gaps (12 days, 2 days, an isolated weighing) and the workout track as `[epoch ms, bpm]` pairs with one malformed entry; the smoke opens a workout's heart-rate chart and fails on any page error. Every rendered chart (`[data-chart]`) must have at least two labelled ticks on each axis (`data-tick="x"`/`"y"`) whose labels do not overlap; the admin role (desktop and 390 px) also opens every wellbeing chart in every window (`chart-*` routes, Day … 10 Years). |
| 17 | Chart rules (§9) | Point series (weight, body composition, heart-rate and SpO₂ means, resting heart rate) are one helper, `lib/plot.ts` `pointLinks`: every measured slot gets a marker (also on dense 10-year charts, smaller), measured slots up to `pointMaxStep(resolution)` slots apart are one solid line (day slots: 7; week and month slots: 1, so any empty week or month dashes), further apart a dashed line; empty slots are skipped, never zero. Blood pressure: `lib/plot.ts` `bpBar` gives one rounded bar from diastolic to systolic of the bucket's latest reading, a filled marker at the systolic end and a hollow one at the diastolic end, coloured by the reading's category (grey without a category); a thin capped whisker from the lowest diastolic to the highest systolic is drawn whenever the bucket holds more than one reading and the range goes beyond the bar (so also a day with two readings). Category bands, the selected-day highlight and the slot-based hover/arrow-key focus (the focused bar is outlined) are unchanged; a legend explains bar, whisker and the categories present. |
| 18 | Render errors | `components/ErrorBoundary.tsx`: every `SlotChart`/`SampleChart`, every `Async` card and the routed page sit in an error boundary that shows an inline error ("… could not be drawn", Try again) instead of unmounting the app; it resets when its data or the URL changes and logs the error to the browser console only. Sample charts drop samples with a non-finite time or value and never label an invalid instant (`lib/ticks.ts` returns no ticks and an empty `clockIn` for it; `isoTime`). Workout heart-rate samples arrive as `{t, bpm}` (§9; the backend converts the stored pairs and reports skipped malformed entries as `excluded`, which the card mentions with the truncation). |
| 19 | Axes, ticks and grid (§9.1) | One pure module, `lib/ticks.ts` (tests in `tests/ticks.test.mjs`), and one drawing component, `components/Chart.tsx` `Axes`, used by `SlotChart`, `SampleChart`, the hypnogram and the sleep timing chart; no chart computes its own ticks (`niceTicks`, `bpScale`, `timingScale`, `slotLabel` and the per-chart `tickLabel`/`yFormat` props are gone). **Density:** at most `floor(px / 80) + 1` x labels and `floor(px / 40) + 1` y labels of the drawn plot size, never fewer than two. **Value axis** (`valueTicks`): the smallest step of 1, 2, 2.5 or 5 × 10ⁿ that fits; the domain is the data extent (plus `include` values such as the BP reference 60–130 mmHg, and the goal) rounded out to the step; bars include zero, point series do not; labels carry at most the step's decimals, trailing zeros dropped, with thousands grouping (`7.5`, `10`, `10,000`). The unit is drawn once, bold, above the value labels (`kg`, `%`, `mmHg`, `bpm`, `h`, `kcal`, `min`, `steps`, the lab unit; `local time` on sleep timing); tick labels carry no unit. The left margin grows with the longest value label. **Time axis** (`timeTicks`): the ladder of §9.1, extended by 10, 20 and 50 years only for spans the 5-year step cannot cover; the smallest step whose ticks in `[start, end)` (sample charts: `[start, end]`) fit the density, else the largest with two ticks. Alignment is computed in the displayed zone's wall clock: whole multiples of the step from midnight; 2-day steps on days 1, 3, …, 29; weeks on Mondays (2-week steps on every other Monday counted from 1970-01-05); 3/6-month steps on Jan/Apr/Jul/Oct and Jan/Jul; 2/5-year steps on years divisible by 2/5. The zone is a fixed offset in minutes (sleep, workout, hourly activity: the source's offset; calendar buckets and lab dates: 0, as their dates are UTC midnights) or an IANA name (heart-rate and SpO₂ days: the subject's zone, else the browser's). **Bucket charts:** a tick is never finer than the buckets (`minStep` = longest bucket; a day-bar chart never gets 12 h ticks, unless that leaves fewer than two ticks); when every tick is a bucket start the label sits under the bucket's centre (it names the bar), otherwise ticks are interpolated inside their bucket (3-year weekly charts). **Labels** (`formatTimeTick`): two lines, the value (`09:00`, `14 Nov`, `Nov`, `2026`) and below it the larger unit (`30 Nov` for hour steps, the year for day/week/month steps) on the first tick and wherever it changes from the previous tick (`00:00` / `1 Dec`, `Jan` / `2027`); a second line keeps labels short enough for 80 px. Labels near the plot edges are shifted inwards so they stay inside the chart. **Clock axes** (`clockTicks`, sleep timing): steps of 15 min … 12 h on hours relative to the wake day's midnight, so 22:00 → 00:00 → 08:00 is continuous; earlier times at the top. **Grid:** a light line at every value tick and every time tick (the hypnogram's stage rows are its y ticks); bands (BP categories, sleep-timing day columns) and the hover/selected bucket are drawn before the grid, data after it. BP charts are 260 px high so 60 … 160 mmHg gets 20 mmHg steps. |
| 20 | Sleep timing and coverage (wellbeing.md §10) | Day view summary: In bed (main session start–end), Fell asleep, Woke up, Asleep span (woke up − fell asleep) next to Asleep (total without awake periods) and Stage coverage %, all on the night's clock (`UTC±hh:mm` named below); a faded night also states its reason. The hypnogram draws the backend's `main_session` (the UI no longer applies the main-session rule; choosing another session in the picker still works). Nights/weeks/months: bars and table rows are faded only for `low_coverage` or `inputs_discarded` (`lib/sleep-plot.ts` `FADED_FLAGS`, `fadedReason`), with the API's reason in the hover/arrow-key readout, in the row's tooltip and on the focusable flag badges; a legend under the chart explains faded bars. Day-resolution tables show Fell asleep, Woke up and Asleep span per night; week/month tables the mean asleep span and the mean and lowest coverage. Overview "Last night" shows `asleep HH:MM–HH:MM` (fell asleep–woke up), or the recorded time without an asleep stage. No sleep screen says "partial" (the activity `partial` flag text stays). The web seed has nights with a 2-hour stage gap and with a stage outside its session; the smoke checks the day-view labels, a faded row and bar with its hover reason, the legend and the overview tile. |

## 9. Chart Rules (decided)

| Chart | Rule |
|---|---|
| Point series (weight, body composition, SpO₂ daily values) | Every measured value has a visible marker. Consecutive measurements are connected even across empty buckets; a connection across a gap longer than the series' expected interval (7 days for daily series) is drawn dashed, so missing periods are visible but the trend stays readable. Empty buckets are never drawn as zero. |
| Blood pressure | Each reading is **one vertical bar from diastolic to systolic** with both ends marked, so the two values of one measurement are always visibly paired. In aggregated buckets (week, month, …) the bar shows the bucket's representative reading (latest), and a thin whisker shows the bucket's full range (lowest diastolic to highest systolic). Background bands show the categories as before. |
| Workout heart rate | The API returns samples as `{t: seconds since workout start, bpm}`; the stored `[epoch ms, bpm]` pairs are converted in the backend. |

### 9.1 Axes, ticks and grid (decided; applies to every chart)

Every chart has labelled ticks on **both** axes and a light grid line at every labelled tick,
so the scale is always readable. Ticks are chosen by one shared algorithm (one implementation
in the chart component), never per chart.

| Rule | Detail |
|---|---|
| Density | Aim for 4–8 labelled ticks per axis, derived from the drawn size: about one x label per 80 px and one y label per 40 px. Never label every unit when that crowds the axis (a month chart does not label 30 days). |
| Value axis | "Nice" steps of 1, 2, 2.5 or 5 × 10ⁿ in the metric's unit (e.g. weight 115, 120, 125 kg; BP 60, 80 … 160 mmHg). The range is padded to the next nice step. Bars start at zero; point series do not have to. The unit is shown once at the axis (kg, mmHg, bpm, %, h, kcal, steps). |
| Time axis | Step from a fixed ladder, the smallest one that respects the density: 15 min, 30 min, 1 h, 2 h, 3 h, 6 h, 12 h, 1 day, 2 days, 1 week (Mondays), 2 weeks, 1 month, 3 months, 6 months, 1 year, 2 years, 5 years. Ticks fall on calendar boundaries in the displayed time zone (whole hours, midnight, the 1st of the month, 1 January). |
| Time labels | Formatted for the step: `09:00` for hour steps; `14 Nov` for day and week steps; `Nov 2026` (or `Nov` within one year) for month steps; `2026` for year steps. The first tick, and every tick where the larger unit changes, adds the larger unit (e.g. `1 Dec` after `30 Nov`, `2027` in a month axis). |
| Clock-time value axes | Charts whose value is a time of day (sleep timing) use hour ticks on the value axis (e.g. 20:00, 22:00 … 10:00, crossing midnight), with a grid line at each. |
| Grid | A light horizontal line at every value tick and a light vertical line at every time tick. Category bands (BP) stay behind the grid. |
| Tooltips and keyboard focus | Unchanged: exact values come from hover and arrow-key focus. Ticks show scale, not data. |
