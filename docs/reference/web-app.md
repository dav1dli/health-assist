# Web App Reference

Scope: the browser-facing app as built. It covers roles, menu and routes, screens, every
HTTP endpoint, the identity contract between nginx and the backend, request boundaries,
behaviour without a database, and chart rules.

Component docs: [web-backend.md](../components/web-backend.md) (FastAPI app, `web serve`),
[web-ui.md](../components/web-ui.md) (React app, build, tests) and
[proxy-and-sign-in.md](../components/proxy-and-sign-in.md) (nginx, oauth2-proxy). Data
semantics behind the endpoints: [clinical.md](clinical.md), [wellbeing.md](wellbeing.md),
[data-model.md](data-model.md).

```text
Browser ─HTTPS─► proxy (nginx)
                   ├─ :8443 main listener   ── auth_request ─► oauth2-proxy (Google)
                   └─ :9443 local admin      ── Basic Auth
                 ─► web (health-assist web serve, :8600, internal network only)
                 ─► PostgreSQL as health_web_read (reads) / health_web_write (writes)
```

## 1. Roles

### 1.1 Roles and requirements

| Role | May |
|---|---|
| `admin` | everything: all APP USAGE and ADMIN screens and endpoints, every subject |
| `user` | all APP USAGE screens; writes profile entries, activity goals, home time zone and manual body measurements for their subject |
| `reader` | all APP USAGE screens, read-only, for their subject |
| no role | nothing: 403 on every role route; `/api/status` and `/api/me` still answer |

Every API route declares one requirement (`web/authorization.py`). The app refuses to start
if a route has none, or if a route other than `/api/healthz` is public.

| Requirement | Meaning | Routes |
|---|---|---|
| `public` | nothing | `/api/healthz` only |
| `identified` | a verified proxy identity; role may be none | `/api/status`, `/api/me` |
| `reader` | role reader, user or admin | all other reads |
| `user` | role user or admin | profile and body-measurement writes |
| `admin` | role admin | every `/api/admin/*` route |

Failures: unknown identity on a role route → 403 `no_access`; role too low → 403
`forbidden`. Hiding menu items in the UI is cosmetic; the backend checks every route.

### 1.2 Subject scoping

| Caller | Subject seen |
|---|---|
| user, reader | their bound subject only. Sending their own key in `?subject=` is accepted; any other → 403 `subject_forbidden` |
| admin | `?subject=<key>`; without it the default subject. Unknown key → 404 `subject_not_found` (no fallback). Malformed key → 422 |

The subject never comes from a request body. Key pattern: `^[a-z0-9][a-z0-9_-]{0,62}$`.
Admin job requests take the subject only from `?subject=` (§4.9).

## 2. Menu and routes

### 2.1 Menu

One table in `src/web/src/app/menu.ts` holds id, label, path, group, section and minimum
role. The sidebar and the route guard both read it.

| Group | Section | Menu item | Path | Min role |
|---|---|---|---|---|
| APP USAGE | – | Overview | `/overview` | reader |
| APP USAGE | Clinical | Lab results | `/clinical/labs` | reader |
| APP USAGE | Clinical | Documents | `/clinical/documents` | reader |
| APP USAGE | Clinical | Intake | `/clinical/intake` | reader (upload and decisions: user) |
| APP USAGE | Clinical | Clinical stats | `/clinical/stats` | reader (assignments: user) |
| APP USAGE | Wellbeing | Activity | `/wellbeing/activity` | reader |
| APP USAGE | Wellbeing | Sleep | `/wellbeing/sleep` | reader |
| APP USAGE | Wellbeing | Body | `/wellbeing/body` | reader |
| APP USAGE | – | Profile | `/profile` | reader |
| ADMIN | – | Data | `/admin/data` | admin |
| ADMIN | – | Operations | `/admin/operations` | admin |
| ADMIN | – | Access | `/admin/access` | admin |
| ADMIN | – | Device sync | `/admin/device-sync` | admin |

### 2.2 Routes

Path routes (`ROUTES` in `menu.ts`); `:name` matches one segment. The backend serves
`index.html` for every non-API GET, so every route can be reloaded and linked.

| Route | Screen | Menu item |
|---|---|---|
| `/`, `/overview` | Overview | Overview |
| `/clinical/labs`, `/clinical/labs/:metric` | Lab results list, metric detail | Lab results |
| `/clinical/documents`, `/clinical/documents/:id` | Document list, document detail | Documents |
| `/clinical/intake`, `/clinical/intake/:id` (also the former `/admin/intake`, `/admin/intake/:id`) | Intake queue with upload, upload review | Intake |
| `/clinical/stats`, `/clinical/stats/mapping` | Metabolic panel; lab name assignments | Clinical stats |
| `/wellbeing/activity` | Activity | Activity |
| `/wellbeing/sleep` | Sleep | Sleep |
| `/wellbeing/body`, `/wellbeing/body/:tab` | Body; tab `weight` (default), `composition`, `blood-pressure`, `heart-rate`, `spo2` | Body |
| `/profile` | Profile | Profile |
| `/admin/data` | Data | Data |
| `/admin/operations`, `/admin/operations/jobs/:id` | Operations, job detail | Operations |
| `/admin/access` | Access | Access |

Rules:

- View state lives in the query string: `window` (`day`, `week`, `month`, `year`, `3y`,
  `10y`), `anchor` (`YYYY-MM-DD`), `source` (64-hex key or `auto`), `metric` (activity:
  `move`, `steps`, `workouts`), `measurement` (composition), `unverified=1` (labs), list
  filters and `offset`. Invalid values fall back to defaults.
- Unknown paths show "Page not found". A route above the caller's role shows "Not available
  for your role" without calling the API.
- Admins: `?subject=` is carried on every in-app link and every API call. It is omitted for
  the default subject. Switching subject on a detail route goes to its list route, because
  ids belong to a subject. An unknown `?subject=` shows a notice instead of calling the API.
  Users and readers never send `subject`.

## 3. Screens

### 3.1 Start-up gate and shell

| Step | Behaviour |
|---|---|
| 1. `GET /api/status` | `unavailable` → full-page "Database unavailable", no menu. Server not answering → "Server unreachable". Both retry after 2, 4, 8, 15, then every 30 s, with "Retry now" |
| 2. `GET /api/me` | `role: null` → "No access" page naming the identity and the sign-in method |
| 3. Shell | Sidebar from the menu filtered by role; top bar with breadcrumbs and (admins) the subject switcher; sidebar footer with identity, role, app and schema version |
| Schema notice | `schema_empty` / `schema_outdated`: admins see the state, schema version and the `health-assist db migrate` hint; others a generic sentence |
| Any later call | `401` → "Sign-in problem" page with the error code. `503 database_unavailable` → re-check `/api/status` (switches to the unavailable page when it is down) |

### 3.2 APP USAGE screens

| Screen | What it shows | API |
|---|---|---|
| Overview | Wellbeing tiles (weight with BMI category, blood pressure with category, last night `asleep HH:MM–HH:MM`, activity today/yesterday against goals, resting heart rate, SpO₂, body composition) and clinical tiles (latest lab values, recent documents). Each value shows its date and domain; tiles link to the history | `GET /api/overview` |
| Lab results | Metric list grouped from coverage rows (units, counts, last date, intake count) with client-side search | `GET /api/clinical/labs` |
| Lab result detail | Trend per unit of exact measured values only (`=` qualifier, origin `clinical`); table of reviewed values (qualifier, unit with "unverified" badge, reference text as printed, origin and quality badges, citation file); mapped "intake assay" results captioned separately; per-unit summary. Unverified units and quality hidden unless `unverified=1` | `…/labs/{metric}/history`, `…/labs/{metric}/summary` |
| Documents | Filtered, paged list (query, kind, dates in the URL) | `GET /api/clinical/documents` |
| Document detail | **Send to intake** (user; imported documents with an original); original (PDF pages, image, Markdown in 30 000-character sections with a source-text toggle) or stored text paged by 8 000 characters; linked values; the accepted proposal's results | `…/documents/{id}`, `…/documents/{id}/original` |
| Intake | Upload box (user; file picker or drag and drop, several files, each sent as raw bytes) and the queue with status, filters and paging; "new revision" on uploads with a revision this browser has not shown yet; refreshes every 4 s while an upload is being read or drafted | `GET /api/intake/queue`, `POST /api/intake/uploads` |
| Intake upload | Left: tabs *Read from image* (the current transcription with its source and version; correct or write it as a new version), *OCR text* and *Original*. Right: the latest draft by kind (laboratory lines, medications, pharmacy sale and items), each line with its page and quote, open questions, the hash check and who wrote it; decisions, chat choices, history. Actions (user): accept and file (open questions must be acknowledged), reject, defer — always for the revision shown; correct or write it in the form (each quote names its layer — text read from the image or OCR — and is checked against it as you type; "Use selected text" takes a selection from the page pane); a revision quoting an outdated transcription shows a warning and cannot be accepted; a Telegram Accept/Reject for the revision shown appears as a notice with **Confirm accept…** / **Confirm reject…** (a decision by the web user, reason prefilled); ask the agent to draft or revise (consent checkbox, one answer box per open question, note); a notice when an agent revision arrived since the browser last showed the upload; once accepted, a warning when lab values of the document could not be assigned to a Clinical stats metric automatically (`/api/clinical/mappings?document_id=`); under an open question the person's answer when the agent kept it open; **Revisions**: every revision with author, request (note, answers marked resolved / still open) and changes (fields, lines added / removed / changed with old → new, questions resolved / new), an earlier revision viewable; **Draft from a table…** (heading, preview of tests × dates with what could not be read, create the draft); withdraw a request; file as unverified; discard the upload with a reason (also after a failed extraction) and reopen it; retry a failed extraction. Refreshes while text is read or a draft is requested | `/api/intake/documents/{id}`, `…/pages`, `…/original`, the write routes of §4.10 |
| Clinical stats | Disclaimer (not a diagnosis); the metabolic syndrome criteria card (each criterion's latest value, date and met / not met / undetermined; "n of 5 met"); a warning with the number of lab values that need a manual assignment (automatic assignment failed) and a hint with the number of other lab names without a graph; per panel metric with values a card: latest value in the display unit, category badge, date and source document (linked), "converted from …"; a chart of all values over time with the classification bands behind them (axis spans the data and the neighbouring band boundaries), filled markers coloured by category, hollow markers for `<`/`>` limits, a dashed line between exact values, readout with the reported value and source; legend of the bands; optional ESC/EAS goal lines (LDL); the cited source (linked) and its note; the counts of left-out values by reason; a table of all values. Metrics without values are listed by name | `GET /api/clinical/stats`, `GET /api/clinical/mappings` |
| Lab name assignments | A warning when lab values need a decision; "Assign automatically" for lines accepted before the automatic rules; lab names of accepted documents not assigned yet (one row per exact context: name, unit, laboratory, specimen, method, reference range; lines, dates, examples; the automatic rules' status and reason, needing a decision first; "all variants" selects the rows with the same name), assign the selection to a panel metric or another key (a warning when the unit is not one the metric converts); imported metric keys not linked, with a link to a panel metric; the assignments in use (automatic ones marked) with revoke (reason) | `/api/clinical/mappings`, `/api/clinical/metric-links` |
| Activity | Move or steps per window against the goal; workouts per window, split by type; day detail with hours and workouts; workout heart-rate chart | `GET /api/wellbeing/activity/view`, `…/activity/workout-heart-rate` |
| Sleep | Day: night timing and coverage, hypnogram of the backend's main session ("include naps" widens it), stage totals with the unrecorded gap, the 7 nights before. Week and Day: timing chart. Month and Year: previous-period comparison (observed-night means; missing nights are not zero) | `GET /api/wellbeing/sleep/view` |
| Body › Weight | Weight series; Day shows BMI, its category or why it is unavailable, the height used and the change; manual entry form (user+) | `…/weight/view`, `POST …/body/measurements` |
| Body › Body composition | Fat %, waist circumference (cm); manual entry form (user+) | `…/body/view` |
| Body › Blood pressure | One bar per bucket on systolic category bands; all readings of the selected day with category, pulse and the source's all-time extremes. No Day window | `…/bp/view`, `…/bp/day` |
| Body › Heart rate, SpO₂ | Day samples; longer windows min/max/mean per bucket; resting heart rate | `…/heart-rate/view`, `…/spo2/view` |
| Profile | Birth date (with age), height with effective date, activity goals, home time zone, paged history per table; edit forms for user+, "View only" for readers | `/api/profile*` |

Wellbeing screen rules:

- One `/api/wellbeing/{metric}/view` request per chart.
- Default windows: Activity week, Sleep week, Weight month, Body composition year, Blood
  pressure month, Heart rate day, SpO₂ week. The anchor defaults to the browser's date.
- Source picker: "Automatic (best source per day)" (default when there are several; shows
  the backend's `auto_rule`) or one series. Buckets name their source; mixed buckets are
  marked "mixed sources".
- Flags appear as chips and a collapsible count. They never hide values.
- Selecting a bar opens its day, or zooms a week or month.
- Manual entry: measurement, day (≤ today), value with at most two decimals sent as a
  string. The success notice says whether the weight refresh was queued (`refresh.queued`)
  or the queue was full.
- Profile writes send the revision that was read (`expected_revision`; goals their own). A
  `409 profile_conflict` shows "Someone else changed this profile" with Reload; nothing is
  retried automatically. A time-zone change reminds that a wellbeing refresh is needed.

### 3.3 ADMIN screens

| Screen | What it shows | API |
|---|---|---|
| Data | Job requests for the selected subject (`refresh_wellbeing` with metric and optional range, `validate_clinical`); document deletion: plan, protected reason, exact filename typed (button disabled otherwise), reason and confirmation | `POST /api/admin/jobs`, `…/documents/{id}/deletion`, `…/delete` |
| Operations | Status tiles (database, schema, migrations, worker, backups, phone sync, app version); job request form (all requestable kinds; `database_check` sent without a subject); job history with cursor paging | `GET /api/admin/system-status`, `GET/POST /api/admin/jobs` |
| Job detail | Job, audit events, result JSON; cancel for queued jobs (reason required) | `…/jobs/{id}`, `…/jobs/{id}/cancel` |
| Device sync | Settings (public URL phones upload to, tier `free`/`full` and the types it asks for); phones with subject, label, token hint, last seen, batches and samples, import state (imported, waiting, not importable), received types per phone, New token, Revoke; Add phone. Creating a phone or a new token opens the pairing dialog: QR code of the PulsHealth pairing code, "Open in PulsHealth" link, copyable URL, token and user id, shown once | `/api/admin/device-sync*` |
| Access | Principals with grant and edit (role, subject, enabled), their audit (filter by principal); subjects with create, rename, time zone and "make default". The subject switcher refreshes after a change | `/api/admin/access/*`, `/api/admin/subjects*` |

Every job request id is a fresh `crypto.randomUUID()`.

### 3.4 Common UI rules

| Topic | Rule |
|---|---|
| Write controls | Rendered only for user and admin. Readers see "View only" |
| Numbers | API decimals stay strings. They are rounded as text (`lib/format.ts` `roundDecimal`, half away from zero, trailing zeros dropped) and grouped for display. Floats are used only for chart geometry and derived chart means. Lab values, units, qualifiers and reference text are shown as stored |
| Instants without offset | Labelled in the subject's home time zone (from `/api/me` or `/api/subjects`), else the browser's |
| Errors | Each card shows its own error banner with Retry. `schema_not_initialized` on a read renders as an empty state |
| Render errors | Every chart, every async card and the routed page sit in an error boundary: an inline "could not be drawn" with Try again; it resets when its data or the URL changes |
| Accessibility | Skip link; labelled `nav` with `aria-current="page"`; below 900 px the sidebar is an off-canvas drawer (Escape closes, focus moves in); native `<dialog>`; each chart is one focusable element (arrow keys move, Enter opens, a live region reads the value) and has a table or readout with the same numbers; `prefers-reduced-motion` stops the spinner |
| Layout | Light theme; grids collapse to one column; tables scroll horizontally; checked at 1366 px and 390 px |

## 4. API endpoints

### 4.1 Conventions

- Base path `/api`. JSON only. No OpenAPI or docs endpoints are served.
- Errors use one envelope: `{"error": "<code>", "message": "<fixed text>", ...extra}`.
  Messages are fixed texts, never exception text, SQL or row values.
- Decimals are strings (exact `NUMERIC` text). Durations are integer milliseconds. Units,
  qualifiers and reference text are verbatim.
- Login: reads use `health_web_read` (read-only session); writes use `health_web_write`.
  Exceptions are noted in the tables.
- "Subject" means scoped by §1.2. "Empty schema" behaviour is in §7.

### 4.2 System (`routers/system.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/healthz` | public | Liveness: `{status: "alive", app_version}`. Never touches the database |
| GET | `/api/status` | identified | `{app_version, database: ok\|unavailable\|schema_empty\|schema_outdated, schema_version}`. Always 200; one direct connection as `health_web_read` per call; no role lookup |
| GET | `/api/me` | identified | `{identity, auth_method, role\|null, subject, subjects?}`. `subjects` (admins only) lists every subject for the switcher. Accepts `?subject=` |

### 4.3 Subjects (`routers/subjects.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/subjects` | reader | `{subjects: [{subject_key, display_name, is_default, home_timezone}]}`: all for admins, own for others; default first |

### 4.4 Overview (`routers/overview.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/overview` | reader, subject | `{subject, quiet_phones, clinical: {latest_labs, recent_documents}, wellbeing: {...}}`; `quiet_phones`: paired phones without an upload for two days ([../components/device-ingest.md](../components/device-ingest.md) §6) |

- `latest_labs` (≤ 12): per metric and unit the newest preferred, valid, confirmed-unit
  clinical value, `domain: "clinical"`, `source: "reviewed_document"`.
- `recent_documents` (≤ 5): `source` is `bundle_import` or `intake_upload`.
- `wellbeing`: `{available, today, weight, blood_pressure, sleep, activity: {goals, today,
  yesterday}, resting_heart_rate, spo2, body}`. Each value carries `date`, `source_key`,
  `source` and `domain: "wellbeing"`. Absent values are `null`; the keys never change.

### 4.5 Profile (`routers/profile.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/profile` | reader, subject | `{subject, display_name, is_default, home_timezone, today, revision, birth_date, height, activity_goals}` |
| GET | `/api/profile/history` | reader, subject | `table=entries\|activity_goals` (default `entries`), `before`, `limit` 1–100 (50) → `{table, revision, items, next_cursor}`, newest first |
| GET | `/api/profile/activity-goals` | reader, subject | `{revision, move_kcal, steps, is_default, recorded_at, recorded_by}`; defaults when unset |
| POST | `/api/profile/entries` | user, subject | `{kind: "birth_date", birth_date, expected_revision}` or `{kind: "height", height_cm, effective_date, expected_revision}`; an explicit `null` clears |
| POST | `/api/profile/activity-goals` | user, subject | `{move_kcal, steps, expected_revision}` |
| PUT | `/api/profile/timezone` | user, subject | `{home_timezone}`; not revisioned (last write wins) |

- "Today" is the date in the subject's home time zone, computed by the database. Height is
  the entry with the greatest `effective_date ≤ today`. Age is completed years; a
  29 February birthday is reached on 1 March in non-leap years.
- Outcomes: saved → `{status: "saved", revision}`; malformed body → 422 `invalid_request`;
  value rejected by the database function → 400 `invalid_profile_entry` (time zone: 400
  `invalid_timezone`); stale revision → 409 `profile_conflict` with the current `revision`.
- Default goals (230 kcal, 10 000 steps) are defined once in `profile.DEFAULT_ACTIVITY_GOALS`.

### 4.6 Clinical (`routers/clinical.py`)

All GET, role reader, subject-scoped. No clinical write routes exist.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/clinical/labs` | Coverage `{items, assay_items}`: observations grouped by metric, unit, unit status, origin, qualifier with count and first/last date; verified mapped intake results grouped by metric and unit |
| GET | `/api/clinical/labs/{metric}/history` | `start`, `end` (inclusive), `limit` 1–100 (100), `include_unverified` (false) → `{metric, include_unverified, items, assay_items}`; rows newest first with ≤ 20 citations each |
| GET | `/api/clinical/labs/{metric}/summary` | `start`, `end` → `{metric, statistic: "sample_mean_not_time_weighted", items, excluded_count}`: per unit from exact observations only |
| GET | `/api/clinical/documents` | `query` ≤ 200, `kind`, `start`, `end`, `limit` 1–100 (50), `offset` 0–100000 → `{items, limit, offset, next_offset}` |
| GET | `/api/clinical/documents/{id}` | `offset` 0–1 000 000, `limit` 1–8000 (8000) → metadata, text page, ≤ 500 linked observations, accepted proposal, `original` descriptor |
| GET | `/api/clinical/documents/{id}/original` | Original bytes after the SHA-256 check, with `X-Health-Source-Sha256` and `X-Health-Original-Source` |

- Reviewed observations carry `source: "reviewed_document"`; mapped intake results carry
  `source: "intake_assay"` and are always in a separate list.
- Originals: intake uploads come from the stored bytes; bundle-imported documents from
  `HEALTH_DOCUMENTS_DIR/<source_files.path>`, opened one path component at a time without
  following symlinks. `.pdf`, `.png`, `.jpg`/`.jpeg`, `.md`, `.txt` are served `inline`;
  other suffixes as an `application/octet-stream` attachment. Files over 64 MiB are not
  served.
- Errors: 400 `invalid_filter` (start after end); 404 `document_not_found` (unknown,
  another subject's or deleted); 404 `original_unavailable`; 409 `integrity_failed` (size
  or SHA-256 differs).
- Details of values, coverage and assay verification: [clinical.md](clinical.md).

### 4.7 Wellbeing (`routers/wellbeing.py`)

All subject-scoped. `source` is a 64-hex series key or `auto`; omitted means the only
source, or `auto` when there are several. Series ranges: `start` inclusive, `end`
exclusive, 1–3661 days, ≤ 400 buckets.

| Method | Path | Role | Purpose | Used by UI |
|---|---|---|---|---|
| GET | `/api/wellbeing/{metric}/view` | reader | One chart: window bounds, series at the window's resolution, sources, extent, goals or reference, window extras. `metric` ∈ `sleep`, `weight`, `bp`, `heart-rate`, `spo2`, `activity` (`activity_metric`), `body` (`measurement`); `window`, `anchor`, `source` | yes |
| GET | `/api/wellbeing/sleep/series` | reader | `start`, `end`, `resolution` day\|week\|month, `source` | no |
| GET | `/api/wellbeing/sleep/graph` | reader | `day`, `source`: sessions, `main_session`, segments | no |
| GET | `/api/wellbeing/sleep/timing` | reader | `start`, `end` (≤ 7 days), `source` | no |
| GET | `/api/wellbeing/sleep/evidence` | reader | `day`, `source` (key), `ordinal`: ≤ 20 citations | no |
| GET | `/api/wellbeing/weight/series` | reader | series parameters | no |
| GET | `/api/wellbeing/weight/day` | reader | `day`, `source`, `after`, `limit` ≤ 100: summary, BMI and category, change, samples | no |
| GET | `/api/wellbeing/body/series` | reader | `measurement` plus series parameters | no |
| GET | `/api/wellbeing/body/latest` | reader | Latest value per body measurement | no |
| POST | `/api/wellbeing/body/measurements` | user | `{measurement, day, value}`; manual entry as `health_web_write` | yes |
| GET | `/api/wellbeing/bp/series` | reader | series parameters | no |
| GET | `/api/wellbeing/bp/day` | reader | `day`, `source`, `after` (pair key), `limit` ≤ 100: all readings of the day and the all-history extremes | yes |
| GET | `/api/wellbeing/heart-rate/series`, `/day` | reader | series parameters; `day`, `source` | no |
| GET | `/api/wellbeing/spo2/series`, `/day` | reader | series parameters; `day`, `source` | no |
| GET | `/api/wellbeing/activity/series` | reader | `metric` move\|steps\|workouts, `resolution` hour\|day\|week\|month (hour: exactly one day) | no |
| GET | `/api/wellbeing/activity/day` | reader | `day`, `source`, `after`, `limit` 1–100 (50): ring values and workouts | no |
| GET | `/api/wellbeing/activity/workout` | reader | `source`, `workout` (keys): one workout | no |
| GET | `/api/wellbeing/activity/workout-heart-rate` | reader | `source`, `workout`: track ≤ 5000 samples as `{t, bpm}` (`t` seconds since start), average, maximum, `excluded` malformed entries | yes |

- Manual entry measurements: `body_weight`, `body_composition.fat_percentage`,
  `body_composition.waist_circumference` (cm). Rejected
  values → 400 `invalid_measurement`. A body-weight entry also queues a `refresh_wellbeing`
  job in the same transaction; a full queue does not fail the entry (`refresh.queued:
  false, reason: "queue_full"`).
- Errors: 400 `invalid_range`; 400 `window_not_supported` (blood pressure Day view); 404
  `interval_not_found`, `workout_not_found`; malformed values → 422.
- Day reads without data answer their shape with `summary: null`.
- Auto source, bucket values, BMI and blood-pressure categories: [wellbeing.md](wellbeing.md).

### 4.8 Admin › Operations (`routers/admin_ops.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/admin/system-status` | admin | `{app_version, database: {state, server_version, schema_version, latest_schema_file}, migrations, jobs: {active, queue_limit, worker_running, kinds}, phones, backup}`. Always 200; with the database down `state` is `unavailable` and the rest is null or `unknown` |
| GET | `/api/admin/jobs` | admin | `before` (job id), `limit` 1–100 (25) → `{items, next_cursor}`, newest first |
| GET | `/api/admin/jobs/{id}` | admin | `{job, result, events (≤ 100), events_truncated}` |
| POST | `/api/admin/jobs` | admin (write) | `{kind, params, reason (5–500), confirmed: true, request_id}`; subject only from `?subject=` |
| POST | `/api/admin/jobs/{id}/cancel` | admin (write) | `{reason}`; only queued jobs |

- Requestable kinds: `database_check` (no subject; a subject → 400), `validate_clinical`
  (without subject: every subject), `refresh_wellbeing` (without subject: the default).
- Outcomes: new → 202; identical repeat of the same `request_id` → 200 with the existing
  job; same id, other content → 409 `request_conflict`; queue full → 409 `queue_full`;
  rejected → 400 `invalid_job_request`; 404 `job_not_found`; 409 `job_not_cancellable`.
- Requests only queue jobs; the worker runs them ([worker-and-jobs.md](../components/worker-and-jobs.md)).
- `backup.status` is `ok`, `failed`, `never` or `unknown` (with a `note`).

### 4.9 Admin › Data (`routers/admin_data.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/admin/documents/{id}/deletion` | admin, subject | Deletion plan: hashes, revision, `accepted`, `can_delete`, `protected_reason`, affected mapped results, `deletion_mode` |
| POST | `/api/admin/documents/{id}/delete` | admin, subject (write) | `{source_sha256, revision, proposal_sha256, accepted, filename, reason (5–500), confirmed: true}` → `{document_id, deleted: true, deletion_mode}` |

- `protected_reason` ∈ `not_intake_upload`, `not_clinical_reviewed`, `not_intake_path`,
  `has_source_records`.
- The server re-reads the plan and compares the typed filename with the stored filename
  (400 `filename_mismatch`). Protected → 409 `document_protected`; stale snapshot → 409
  `deletion_conflict`. The database function re-checks everything under the clinical
  filing lock. There is no undelete; a receipt stays in `health.document_deletions`.
- Reads use `health_web_read`; the delete uses both logins.

### 4.10 Intake (`routers/intake.py`)

Subject-scoped; reads need `reader`, writes `user` (the actor is the caller's identity).
Every write names the hashes the caller reviewed; rules and states:
[clinical.md](clinical.md) §9.

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/intake/queue` | reader | `start`, `end`, `query` ≤ 200, `kind`, `limit` 1–100 (50), `offset` 0–100000 → `{items, limit, offset}` |
| GET | `/api/intake/documents/{id}` | reader | Upload metadata (no page text), latest proposal with payload and `hash_verified`, decisions, draft requests with their answers, `revisions` (newest first: author, actor, the request it answers with each answer's outcome, changes against the revision before), filed document, events; for an upload not extracted yet its `status` and `failure_code` |
| GET | `/api/intake/documents/{id}/revisions/{n}` | reader | One earlier revision: `{revision, sha256, payload, created_at, hash_verified}` |
| GET | `/api/intake/documents/{id}/pages` | reader | `{source_sha256, extraction_method, pages}` (untrusted content) |
| GET | `/api/intake/documents/{id}/original` | reader | Original bytes after the SHA-256 check, `inline`, stored media type |
| POST | `/api/intake/uploads?filename=` | user | The file as `application/octet-stream`, ≤ 10 MiB → 201 `{document_id, sha256, status, duplicate, media_type, filename}`; 200 with `duplicate: true` for the same bytes |
| POST | `/api/intake/documents/{id}/retry-extraction` | user | `{}` |
| POST | `/api/intake/documents/{id}/draft-requests` | user | `{expected_source, base_revision, note, answers, consent: true}` → 201 the request; `answers` `[{question, answer}]` (≤ 20) for open questions of the base revision ([../spec/intake.md](../spec/intake.md) §6.5) |
| POST | `/api/intake/draft-requests/{id}/cancel` | user | `{}` |
| POST | `/api/intake/documents/{id}/proposals` | user | `{expected_source, expected_revision, proposal}` (≤ 512 KiB) → 201 `{revision, sha256, duplicate}`; labelled `human_form` |
| POST | `/api/intake/documents/{id}/decisions` | user | `{expected_source, expected_revision, expected_proposal, decision: accept\|reject\|defer, reason, acknowledge_clarifications}` → decision, plus `lines_mapped`, `auto_assigned`, `needs_decision`, `unmapped` (lab lines and Clinical stats, clinical-stats spec §3.1) |
| POST | `/api/intake/documents/{id}/file-unverified` | user | `{expected_source}` → `{filed_document_id, duplicate}` |
| POST | `/api/intake/documents/{id}/discard` | user | `{expected_source, reason}` (1–500) → `{document_id, discarded: true}`; refused for accepted or filed uploads and while the text is being read |
| POST | `/api/intake/documents/{id}/reopen` | user | `{}` → `{document_id, discarded: false}` |
| GET | `/api/intake/documents/{id}/table` | reader | `heading` (3–200) → `{found, page, columns, rows, issues, lines}`: preview of a lab history table, nothing written |
| POST | `/api/intake/documents/{id}/table-draft` | user | `{expected_source, expected_revision, heading}` → 201 `{revision, sha256, duplicate, lines, issues}` (labelled `table_parser`) |
| POST | `/api/intake/from-document/{document_id}` | user | `{}` → 201 the upload (or the existing one, `duplicate: true`); 409 `original_unavailable`, `integrity_failed` |
| POST | `/api/intake/documents/{id}/transcriptions` | user | `{expected_source, expected_version, pages}` (one text per page, ≤ 1 MiB) → 201 `{document_id, version}`; a person's transcription version |

Errors: 404 `document_not_found`, 410 `document_deleted`, 409 `integrity_failed`, 409
`stale_view` (reload and review again), 409 `intake_refused` (not allowed in this state),
409 `draft_request_open`, 400 `invalid_upload`, 400 `invalid_proposal`, 400 `invalid_filter`,
422 `invalid_request` (e.g. no consent). The former `/api/admin/intake/*` routes are gone.

### 4.12 Clinical stats (`routers/clinical_stats.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/clinical/stats` | reader | `{sex, metrics, metabolic_syndrome, disclaimer}`: per panel metric the reference (bands, sex bands, goals, source, note, accepted units) and `points` (date, qualifier, value, original value and unit, `converted`, category, sources), `latest`, `excluded` |
| GET | `/api/clinical/mappings` | reader | `?document_id=` (one intake document's lines) → `{unmapped, needs_decision, observation_metrics, mappings, links, panel}`; each unmapped group has `status` (`needs_decision`, `assign`, `revoked`, `other`), `suggested`, `hint` |
| POST | `/api/clinical/mappings` | user | `{contexts, canonical_metric, reason?}` (≤ 128 KiB) → 201 `{canonical_metric, mappings_created, lines_applied}` |
| POST | `/api/clinical/mappings/auto` | user | `{}` → `{auto_assigned, mappings_created, needs_decision}` (clinical-stats spec §3.1) |
| POST | `/api/clinical/mappings/{mapping_id}/versions/{version}/revoke` | user | `{reason}` |
| POST | `/api/clinical/metric-links` | user | `{observation_metric, canonical_metric, reason?}` → 201 |
| POST | `/api/clinical/metric-links/{id}/revoke` | user | `{reason}` |

Errors: 409 `mapping_refused` (the message says why), 400 `invalid_metric`.

### 4.11 Admin › Access (`routers/admin_access.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/admin/access/principals` | admin | `include_disabled` (default true) → `{items}`; the local admin is not listed |
| POST | `/api/admin/access/principals` | admin (write) | `{identity, role, subject_key?, auth_method: "google"}` → 201; existing identity → 409 `principal_exists` |
| PATCH | `/api/admin/access/principals/{id}` | admin (write) | Any of `{role, subject_key, enabled}` |
| GET | `/api/admin/access/events` | admin | `principal`, `before`, `limit` 1–200 (50) → `{items, next_cursor}`. Reads as `health_web_write`, the only web login with SELECT on `access.principal_events` |
| POST | `/api/admin/subjects` | admin (write) | `{subject_key, display_name, home_timezone="UTC"}` → 201; 409 `subject_exists`, 400 `invalid_subject` |
| PATCH | `/api/admin/subjects/{key}` | admin (write) | Any of `{display_name, home_timezone}` |
| POST | `/api/admin/subjects/{key}/default` | admin (write) | Body `{}`; makes the subject the default |

- Admins have no subject; user and reader need one (400 `invalid_principal`). Becoming
  admin clears the subject.
- An admin cannot change their own principal (409 `own_principal`); the local admin is the
  recovery path.
- There is no DELETE; disable with `enabled: false`.
- After a change this process clears its principal cache; other processes follow within
  `HEALTH_PRINCIPAL_CACHE_SECONDS`.

### 4.13 Admin › Device sync (`routers/admin_device_sync.py`)

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | `/api/admin/device-sync` | admin | `{settings, tiers, connections}`; `settings` is null until saved; connections carry batch and sample counts, never tokens or hashes |
| PUT | `/api/admin/device-sync/settings` | admin (write) | `{public_url, tier}`; https, or http only for a local-network host (400 `invalid_settings`) |
| POST | `/api/admin/device-sync/connections` | admin (write) | `{subject_key, label}` → 201 `{connection, token, user_id, public_url, tier, pairing_code, qr_svg}` (`qr_svg`: SVG markup of the QR code; the page shows it through a `blob:` URL); 409 `settings_missing`, 400 `invalid_connection` |
| GET | `/api/admin/device-sync/connections/{id}/types` | admin | `{types: {identifier: samples}}` received so far |
| POST | `/api/admin/device-sync/connections/{id}/token` | admin (write) | Body `{}`; new token, same answer shape as create; 404 `connection_not_found` when revoked or unknown |
| POST | `/api/admin/device-sync/connections/{id}/revoke` | admin (write) | Body `{}`; 404 `connection_not_found` when already revoked |

- The token appears only in the create and new-token answers (`Cache-Control: no-store`);
  the database keeps its SHA-256 and last four characters.
- The service that receives the uploads: [../components/device-ingest.md](../components/device-ingest.md).

### 4.12 Common error codes

| Status | Code | Cause |
|---|---|---|
| 400 | `bad_request` | Malformed request, client disconnected |
| 401 | `identity_missing`, `identity_duplicated`, `identity_malformed`, `proxy_token_invalid`, `dev_identity_not_loopback` | Identity headers (§5.2) |
| 403 | `no_access`, `forbidden`, `subject_forbidden`, `origin_not_allowed` | §1, §6 |
| 404 | `not_found`, `subject_not_found` | Unknown API path or method; unknown subject |
| 409 | `schema_not_initialized` | Schema missing (§7) |
| 413 | `request_too_large` | Body over `HEALTH_MAX_BODY_BYTES` (intake upload: 10 MiB; intake proposal: 512 KiB) |
| 415 | `json_required` | Write without `application/json` |
| 415 | `octet_stream_required` | Intake upload without `application/octet-stream` |
| 421 | `host_not_allowed` | `Host` not allowed |
| 422 | `invalid_request` | Validation; the message names the fields, never their values |
| 429 | `rate_limited` | Rate limit; `Retry-After: 60` |
| 500 | `internal_error` | Unexpected exception; logged by type only |
| 503 | `database_unavailable` | Cannot connect, login refused, pool timeout |
| 503 | `query_timeout` | A statement ran into its timeout; the database is up, so the page stays and shows the error |

## 5. Identity

### 5.1 Front door

| Listener | Authentication | Identity sent |
|---|---|---|
| Main HTTPS listener (container port 8443) | nginx `auth_request` to oauth2-proxy (Google). Unauthenticated: `/api/*` → 401 `sign_in_required`, other paths → redirect to `/oauth2/start` | `google`, the verified email from oauth2-proxy |
| Main listener with `HEALTH_GOOGLE_SIGNIN=off` (default) | Never proxies; answers 503 | none |
| Local-admin listener (container port 9443) | nginx Basic Auth (`local_admin.htpasswd`), source CIDR allowlist | `local`, the Basic Auth user name |
| Backend | uvicorn on internal networks, no published port | – |

nginx (not oauth2-proxy) sets the identity headers. Listener setup, oauth2-proxy settings
and allowlists: [proxy-and-sign-in.md](../components/proxy-and-sign-in.md).

### 5.2 Header contract (nginx → backend)

| Header | Main listener | Local-admin listener |
|---|---|---|
| `X-Health-Auth-Method` | `google` | `local` |
| `X-Health-Subject` | verified email (`$upstream_http_x_auth_request_email`), lower-cased by the backend | `$remote_user` |
| `X-Health-Proxy-Token` | content of `HEALTH_PROXY_TOKEN_FILE` | content of `HEALTH_LOCAL_PROXY_TOKEN_FILE` |

nginx rules (`containers/nginx/*.conf.template`, `proxy-common.conf`):

- Every proxied `location` sets all three headers unconditionally, which replaces any
  client-supplied value.
- `proxy-common.conf` clears `Authorization`, `Cookie`, `Forwarded`, `X-Real-IP`, every
  `X-Forwarded-*` and every `X-Auth-Request-*` header towards the backend, and forwards
  `Host` as `$http_host`.

Backend rules (`web/identity.py`):

- Identity is required on every `/api/*` path except `/api/healthz`. Static paths need
  none; nginx gates them and the SPA is public code.
- Each header must appear exactly once: missing → 401 `identity_missing`, repeated → 401
  `identity_duplicated`.
- The token selects the listener: `local` is accepted only with the local token, `google`
  only with the main token. Wrong token → 401 `proxy_token_invalid`. Tokens are compared
  in constant time.
- Values must be ASCII. `google` subjects must look like an email (≤ 254 characters);
  `local` names match `^[A-Za-z0-9._-]{1,64}$`. Otherwise 401 `identity_malformed`.
- Tokens are at least 32 characters and must differ. Without the local token file, local
  sign-in is disabled.
- No other header (`X-Forwarded-Email`, `X-Auth-Request-*`, `Authorization`, …) is read.
  uvicorn runs without proxy-header rewriting.
- Development: `HEALTH_DEV_IDENTITY=local:<name>|google:<email>` replaces the headers. It
  is refused at start unless `HEALTH_BIND_HOST` is loopback, and per request when the
  connection's local address is a non-loopback IP (401 `dev_identity_not_loopback`).

### 5.3 Principals (`access.principals`)

| Column | Meaning |
|---|---|
| `id` | identity key (bigint) |
| `auth_method` | `google` only; the local admin is not stored |
| `identity` | lower-case verified email, 3–254 characters |
| `role` | `admin`, `user` or `reader` |
| `subject_key` | bound subject; `NULL` exactly when the role is `admin` |
| `enabled` | soft disable; rows are never deleted |
| `created_at`, `created_by`, `updated_at`, `updated_by` | audit |

`access.principal_events` holds one append-only row per create or update with the
resulting state and the actor.

Lookup (`web/principals.py`):

| Identity | Result |
|---|---|
| `local:<name>` | `admin`, all subjects; no database lookup |
| `google:<email>` with an enabled row | that row's role and subject |
| `google:<email>` without an enabled row | no role (403 `no_access`) |
| schema missing | no role for every Google identity; only the local admin works |
| database unavailable | 503 `database_unavailable` on role routes; `/api/me` answers `role: null` |

A Google account becomes admin only through an explicit row. Lookups run as
`health_web_read` and are cached per process for `HEALTH_PRINCIPAL_CACHE_SECONDS`
(default 30, 0–60), so role changes apply within that time.

### 5.4 Audit actor

Every write records the actor from the verified identity: `google:<email>` or
`local:<name>`. It never comes from a request body; bodies reject unknown fields. Actor
columns (`requested_by`, `actor`, `recorded_by`, `created_by`, `updated_by`, and the
deletion receipt) allow up to 320 characters, which fits any valid email. Places:
`ops.jobs.requested_by`, `ops.job_events.actor`, profile and goal entries, manual body
measurements, document deletion receipts, subjects, principals and principal events.
CLI writes use `local:<os user>`; the worker uses `worker:<host name>`.

## 6. Request boundaries

One ASGI middleware (`web/middleware.py`) runs before any route, in this order:

| # | Check | Failure |
|---|---|---|
| 1 | `Host` must be in `HEALTH_ALLOWED_HOSTS`. A `name` entry matches any port; `name:port` only that port | 421 `host_not_allowed` |
| 2 | An `Origin` header, when present, must appear once and be in the effective origins: `HEALTH_ALLOWED_ORIGINS`, or when empty `http://` and `https://` of each allowed host | 403 `origin_not_allowed` |
| 3 | Identity on `/api/*` except `/api/healthz` (§5.2) | 401 |
| 4 | Per-identity sliding window of 60 s: reads (GET, HEAD, OPTIONS) `HEALTH_READ_RATE_LIMIT` (600), writes (other methods) `HEALTH_WRITE_RATE_LIMIT` (30) | 429 `rate_limited`, `Retry-After: 60` |
| 5 | API writes: POST, PUT, PATCH and any write with a body need `Content-Type: application/json`; `POST /api/intake/uploads` needs `application/octet-stream` (`BODY_RULES` in `middleware.py`) | 415 `json_required`, `octet_stream_required` |
| 6 | API write body ≤ `HEALTH_MAX_BODY_BYTES` (8192), checked on `Content-Length` and while reading; intake upload ≤ 10 MiB, intake proposal ≤ 512 KiB, intake transcription ≤ 1 MiB | 413 `request_too_large` |
| 7 | Exceptions escaping the app become the 500 envelope; their text is never sent | 500 `internal_error` |

Response headers on every response, including static files and errors:

| Header | Value |
|---|---|
| `X-Content-Type-Options` | `nosniff` |
| `Referrer-Policy` | `no-referrer` |
| `Content-Security-Policy` | `default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'` |
| `Cache-Control` | `no-store`, unless the response set its own |

Rules:

- Rate limits are per process and reset on restart (`web/limits.py`). There is no global
  concurrency limit; bursts wait for a pooled connection (`HEALTH_DB_POOL_MAX_SIZE`).
- A known API path with an unsupported method gets 404 `not_found`, not 405.
- Static caching: `assets/*` (hashed names) `public, max-age=31536000, immutable`; other
  files `no-cache`; `index.html` and the SPA fallback `no-store`. A missing `assets/*`
  file is 404, not `index.html`.
- nginx limits request bodies to 1 MiB before the backend's own cap; only
  `/api/intake/uploads` allows 11 MiB (a location of its own on both listeners).

## 7. Database unavailable and empty schema

The app never touches the database at start-up. Pools are created on first use, so
`web serve` starts with PostgreSQL down. Compose does not make `web` depend on `postgres`.

| State | Backend | UI |
|---|---|---|
| Database unreachable (at start or later) | `/api/healthz` 200. `/api/status` `database: "unavailable"`. Data routes 503 `database_unavailable`. Google principal lookups fail with 503; `/api/me` answers `role: null`. Local admin keeps role admin; `/api/admin/system-status` answers with `state: "unavailable"` | Full-page "Database unavailable" with automatic retry; no menu. Any later 503 `database_unavailable` re-checks the status |
| Reachable, schema empty (no `health.schema_migrations` or no rows) | `/api/status` `schema_empty`. Read routes catch SQLSTATE `42P01`/`3F000` and answer their normal shape with empty lists (`subject: null`, revision 0, default goals). Document and upload detail → 404. Admin routes without such handling and writes → 409 `schema_not_initialized`. Only the local admin has a role | Normal shell with a schema notice; screens show empty states; `schema_not_initialized` renders as an empty state |
| Schema older than the app's schema files | `/api/status` `schema_outdated` with `schema_version` | Shell with the notice; admins see the `db migrate` hint |

`/api/status` compares the newest applied version with the newest schema file. The web app
refuses to start without the schema files (`HEALTH_SCHEMA_DIR`), which define the expected
version.

## 8. Chart rules

Charts are hand-written SVG in `src/web/src/components/Chart.tsx`: `SlotChart` (bucketed
series over calendar slots) and `SampleChart` (time-stamped samples). The hypnogram and
the sleep timing chart (`features/wellbeing/sleep/SleepGraphs.tsx`) use the same `Axes`.
Pure helpers live in `src/web/src/lib/` and are unit-tested.

| Chart | Rule |
|---|---|
| Point series (weight, body composition, heart-rate and SpO₂ means, resting heart rate) | `lib/plot.ts` `pointLinks`: every measured slot gets a marker (smaller on dense 10-year charts). Measured slots up to `pointMaxStep(resolution)` slots apart are one solid line: day slots 7, week and month slots 1 (so any empty week or month dashes). Further apart: a dashed line. Empty slots are skipped, never drawn as zero |
| Blood pressure | `lib/plot.ts` `bpBar`: one rounded bar from diastolic to systolic of the bucket's latest reading; filled marker at the systolic end, hollow at the diastolic end; coloured by the reading's category (grey without one). A thin capped whisker from the lowest diastolic to the highest systolic appears when the bucket holds more than one reading and the range goes beyond the bar. Systolic category bands come from the backend's reference table. A legend explains bar, whisker and the categories present. Chart height 260 px |
| Sleep bars and rows | Faded only for flags `low_coverage` or `inputs_discarded` (`lib/sleep-plot.ts` `FADED_FLAGS`, `fadedReason`); the API's reason appears in the readout, the row tooltip and the flag badges; a legend explains faded bars. Other flags are hints only |
| Hypnogram | Draws the backend's `main_session` (`lib/sleep-plot.ts` `nightView`); the UI does not apply its own main-session rule. Picking another session still works |
| Sample charts (heart rate, SpO₂ day, workout heart rate) | Samples with a non-finite time or value are dropped. Lines break at gaps (workout: 5 min). Invalid instants are never labelled (`ticks.ts` returns no ticks, `clockIn` returns empty) |
| Workout heart rate | The API returns `{t, bpm}` with `t` in seconds since the workout start; the backend converts stored `[epoch ms, bpm]` pairs and reports skipped entries as `excluded` |
| Interaction | Hover and arrow-key focus show exact values in a live readout; the focused bar is outlined; Enter selects. Ticks show scale, not data |

### 8.1 Axes, ticks and grid

One pure module computes every tick: `src/web/src/lib/ticks.ts` (tests in
`src/web/tests/ticks.test.mjs`). One component draws them: `Chart.tsx` `Axes`. No chart
computes its own ticks.

| Rule | Detail |
|---|---|
| Density | At most `floor(px / 80) + 1` x labels and `floor(px / 40) + 1` y labels of the drawn plot size; never fewer than two |
| Value axis (`valueTicks`) | Smallest step of 1, 2, 2.5 or 5 × 10ⁿ that fits. Domain = data extent plus `include` values (for example the blood-pressure reference 60–130 mmHg, the goal), rounded out to the step. Bars include zero; point series do not |
| Value labels (`formatValueTick`) | At most the step's decimals, trailing zeros dropped, thousands grouped (`7.5`, `10`, `10,000`) |
| Unit | Drawn once, bold, above the value labels (`kg`, `%`, `mmHg`, `bpm`, `h`, `kcal`, `min`, `steps`, the lab unit; `local time` on sleep timing). Tick labels carry no unit. The left margin grows with the longest value label |
| Time axis (`timeTicks`) | Ladder: 15 min, 30 min, 1 h, 2 h, 3 h, 6 h, 12 h, 1 day, 2 days, 1 week, 2 weeks, 1 month, 3 months, 6 months, 1 year, 2 years, 5 years; then 10, 20, 50 years only for spans 5 years cannot cover. Take the smallest step whose ticks in `[start, end)` fit the density (sample charts: `[start, end]`); else the largest step with two ticks |
| Alignment | In the displayed zone's wall clock: whole multiples of the step from midnight; 2-day steps on days 1, 3, …, 29; weeks on Mondays (2-week steps on every other Monday counted from 1970-01-05); 3- and 6-month steps on Jan/Apr/Jul/Oct and Jan/Jul; 2-, 5-, 10-year steps on years divisible by the step |
| Displayed zone | A fixed offset in minutes (sleep, workout, hourly activity: the source's offset; calendar buckets and lab dates: 0, since their dates are UTC midnights) or an IANA name (heart-rate and SpO₂ days: the subject's zone, else the browser's) |
| Bucket charts | A tick is never finer than the buckets (`minStep` = longest bucket), unless that leaves fewer than two ticks. When every tick is a bucket start, the label sits under the bucket's centre (it names the bar); otherwise ticks are interpolated inside their bucket |
| Time labels (`formatTimeTick`) | Two lines. Line 1: `09:00` (minute and hour steps), `14 Nov` (day and week steps), `Nov` (month steps), `2026` (year steps). Line 2: the larger unit (the day for hour steps, the year for day, week and month steps) on the first tick and wherever it changes from the previous tick |
| Edges | Labels near the plot edges are shifted inwards so they stay inside the chart |
| Clock axes (`clockTicks`, sleep timing) | Steps of 15 min, 30 min, 1, 2, 3, 6 or 12 h on hours relative to the wake day's midnight, so 22:00 → 00:00 → 08:00 is continuous; earlier times at the top |
| Grid | A light line at every value tick and every time tick (the hypnogram's stage rows are its y ticks). Drawing order: bands (blood-pressure categories, sleep-timing day columns) and the hover/selected bucket, then the grid, then data |
| Test hooks | Every chart is a `figure[data-chart]`; tick labels carry `data-tick="x"` or `data-tick="y"` |

### 8.2 Calendar windows

`src/web/src/lib/time.ts`: all dates are `YYYY-MM-DD` and arithmetic is on UTC calendar
days, matching the backend's window bounds. Windows are `[start, end)`; weeks start on
Monday. Slots are the bucket starts the API returns as `bucket_start`, at most 400.

## 9. Limits and known gaps

- Clinical stats covers the metabolic panel only; other lab metrics are in Lab results.
- Intake is read-only: there is no decision endpoint; decisions are not possible from the
  web app.
- Changing a home time zone does not queue a wellbeing refresh; run one from Admin › Data
  or `health-assist stats refresh`.
- Many wellbeing endpoints (series, day, graph, timing, evidence, workout, latest) are
  served but not used by the UI, which reads one `/view` per chart.
- Rate limits and the principal cache are per process and reset on restart.
- Proposal hashes of intake uploads are not re-verified (`hash_verified: false`).
- No access log is written by the backend or nginx (nginx logs 5xx status codes only).
