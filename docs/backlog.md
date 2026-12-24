# Backlog

Open work, one line per item. Nothing here is implemented. Current behaviour is described in
[design.md](design.md) and the references.

## Data intake

| Item | Notes |
|---|---|
| Intake rework | In progress ([spec/intake.md](spec/intake.md)): write path, extraction job, proposal model, web API and Intake page, discard, transcription from page images, intake service, the intake-drafting skill and the Telegram flow (uploads, chat links, review cards, confirm-in-web) done; see the review items below |
| Intake review: usability (from first real use) | Done: answers per open question, revision history with changes, answered/still-open state per question, "revision N from the agent is ready" banner and a "new revision" mark in the queue ([spec/intake.md](spec/intake.md) §6.5). Next: test with real documents and collect what is still unclear |
| Intake conventions in the profile | Per-person, private (database, backups; never Git): e.g. the correct spelling of the person's name (enables `user_authorized_partial_match` for misspelled names), recurring pharmacy or laboratory names; edited in Profile; given to the agent at claim time as the person's instructions, not evidence; "remember for future documents" next to an answer. Generic rules (e.g. the EUR default) stay reviewed repository code |
| Intake drafting trigger (decide) | Decided for now: (a) the schedule runs every minute (`intake-drafting` cron, gated by `agent/scripts/intake_pending.py`; up to a minute of delay, the model runs only when open requests change), plus `/intake_drafting`. Later, if a minute is too slow: (b) push: `intake.request_draft()` sends `NOTIFY`, the intake service listens and posts an HMAC-signed request to a Hermes webhook route (`platforms.webhook`, route option `cron_job`) on the agent network, which runs the job at once; the schedule stays as a fallback. (b) needs a `hermes_webhook_secret`, the Hermes route in the registration, and a check of the signing format of Hermes v0.22.2. The web backend never talks to Hermes in either |
| Import of new device exports | Designed fresh against the current schema; applies the wellbeing defaults, re-import as upsert by source and time range, summary report; uses the midnight split of [reference/wellbeing.md](reference/wellbeing.md) §3.3 |
| Apple Health sync via PulsHealth: proof of concept | Done: receiver and findings ([spec/apple-health-sync.md](spec/apple-health-sync.md) §4, §6); the ingest service, Admin › Device sync pairing (QR) and batch storage followed (§7). Still open from real use: background uploads with Tailscale On Demand, whether the scale also syncs into Huawei Health, sync identifiers vs Huawei export record ids. Original item: Spec: [spec/apple-health-sync.md](spec/apple-health-sync.md). Huawei Health on iPhone writes BP, SpO₂, heart rate and sleep stages into Apple Health. Use the PulsHealth iOS app (Apache-2.0, unmodified, App Store) pointed at our own receiver for the Puls Sync Protocol v1 (`POST /v1/batches`, gzipped NDJSON, bearer token). Start on the free tier (5 types, last 30 days) to settle setup, receiver, storage and the integration with the wellbeing views: proposed types BP, heart rate, SpO₂, sleep, weight (check whether systolic and diastolic count as one type or two). Log samples per type and day to measure real volumes. Open questions to answer with real data: BP pairing (correlation kept or pair by time), sleep stage mapping, which types Huawei writes, the source app ID Huawei Health uses |
| Apple Health sync transport over Tailscale | Done: proxy listener 8445 (`HEALTH_DEVICE_SYNC=on`) → `device-ingest` ([components/device-ingest.md](components/device-ingest.md)). Original item: Over the existing tailnet with the `ts.net` certificate (the app needs HTTPS; `100.x` is not accepted as plain `http`). `device-ingest` on `127.0.0.1`, not behind the Google sign-in (bearer token); `tailscale serve` for the proof of concept, a dedicated proxy listener for full sync. Phone: Tailscale VPN On Demand with the `*.ts.net` trigger ([deployment-local.md](deployment-local.md) §7.1 step 3); verify that background uploads trigger it. Details: [spec/apple-health-sync.md](spec/apple-health-sync.md) §3–4 |
| Apple Health sync via PulsHealth: full sync | After the proof of concept. A setting selects the tier, `free` (the 5 proof-of-concept types, 30-day window) or `full` (PulsHealth Pro: every type in [reference/wellbeing.md](reference/wellbeing.md) §2.2 plus activity, sync start date set to the last Huawei export date). The tier decides which types the setup guide and coverage report expect, so a type outside the tier shows as "not synced" rather than as missing data. Switching tiers needs no migration. Receiver: new `ingest_source` `apple_health_sync`, one source file per batch (idempotent by batch ID and hash), one record per sample keyed by Apple Health UUID, deletions mark the observation retracted and keep the raw record, user-entered samples stored as `manual` origin, clinical record types refused; one token file per person bound to one subject; its own database role limited to the ingest function |
| Device data from several channels | Partly done (Apple Health import, [spec/apple-health-sync.md](spec/apple-health-sync.md) §8): every source app is its own series, nothing is pooled, activity auto choice ranks the iPhone last. Still open: admin-managed stream mapping and per-metric priority, BP pairing for Apple Health, export-vs-sync precedence. Original item: Huawei exports and Apple Health sync carry the same measurements; other apps (e.g. a scale app) write to Apple Health too. Named measurement streams map (channel, source app, device) to one stream, managed by the admin in the web app like lab name assignments; unmapped sources are stored but excluded from derived stats until approved. Per stream, metric and local day the Huawei export wins when it has data, otherwise Apple Health; the choice is rebuilt at each refresh in a derived selection table with the reason, raw rows are never changed. Different streams are never pooled or summed (steps). Stream priority per metric, set by the admin: the primary stream wins every local day it has data; a lower stream is used only for a day the primary has none (e.g. watch not worn), marked as fallback; never mixed within a day. Decided default: the watch (Huawei Health) over the iPhone for steps and active energy, since the watch is worn all day and the phone only sometimes. Depends on "Import of new device exports" |
| Device data storage size | Naive storage of every sample is about 1.5–2.5 GB per person and year (estimate). Avoid it: no Apple Health backfill of the period an export covers; hourly or daily aggregates instead of raw samples for steps, energy and distance; sync only used types; raw record payload keeps only metadata not already in columns. Daily compressed blocks for dense heart rate and SpO₂ only if measurements show the need. No pruning of raw copies |
| Intake lab results as observations | Decide whether accepted intake lab results become numeric observations directly, not only through assay mappings |
| Transcription ↔ original link | Record at load which PDF a bundle transcription belongs to, so its detail shows linked observations and its original is the PDF |
| Clinical de-duplication | Preference logic between duplicate clinical values; today `is_preferred` is taken as stored |

## Wellbeing

| Item | Notes |
|---|---|
| Refresh on home time zone change | Queue a wellbeing refresh when a subject's home time zone changes; today derived stats keep the old zone until refreshed |
| Time-effective activity goals | Goals with an effective date instead of one current value |
| Activity refresh | Method column on activity days and a rebuild from source records |
| Keep rows without device or source | Store them with a quality flag instead of excluding them (`missing_device_or_source`) |
| Body composition day placement | Place device rows by recorded offset or home time zone instead of the UTC date |
| Clinical values in Body charts | Show clinical body-composition values as separately marked points |
| Plausibility ranges | Optional per-subject ranges that flag outlier wellbeing values without dropping them |
| Unused activity value | Remove or map the never-produced `other` value of `activity_workouts.activity` |

## Web app and agent

| Item | Notes |
|---|---|
| Clinical stats, next | Metabolic panel, biological sex, waist circumference and the metabolic syndrome checklist done ([spec/clinical-stats.md](spec/clinical-stats.md)). Later: derived values (non-HDL, TG/HDL from the same sample), event markers (treatment, diet), a printable visit summary, out-of-category notices on the Overview, Hermes-suggested lab name assignments |
| LLM analysis in dashboards | Analysis panels that call the model with bounded read tools |
| Web chat | Chat panel in the web app alongside Hermes over Telegram |
| Unused wellbeing endpoints | Keep or drop the wellbeing endpoints the UI does not call ([reference/web-app.md](reference/web-app.md) §4.7) |
| Operations live updates | Admin › Operations does not poll job state; a reload shows progress |
| Multi-subject agent API | One agent API instance answers for one subject today |
| Agent token rotation | A command for it; today replace the file, re-run `hermes-register`, restart `agent-api` and `hermes` |
| Agent API defaults | Change the code defaults of `HEALTH_AGENT_URL` and `HEALTH_AGENT_ALLOWED_HOSTS` from `medical-api` to `agent-api` (Compose overrides them) |
| Agent API metric name length | Align the agent API cap (128 characters) with the schema and web API (200) |
| Agent API rate limiter | Shared or persistent limiter; today it is in memory per process |
| Unused Hermes settings | Remove or use `MEDICAL_API_URL` and `MEDICAL_API_TOKEN_FILE` in the `hermes` service |
| Sign-in redirect | Keep the query string when redirecting after sign-in (today `rd=$uri`) |
| Other identity providers | Providers other than Google; local non-admin users |

## Platform and operations

| Item | Notes |
|---|---|
| Row-level security | PostgreSQL RLS per subject as a second layer under backend scoping; read logins see every subject today |
| Agent API network | Restrict `agent-api` to the `agent` network, with a separate path for `agent smoke` |
| Observation provenance constraints | Enforce provenance and domain agreement of `observation_sources` in the schema; today `db check` reports them |
| Clinical time offsets | Move `health.source_records` and `health.observations` from text `timezone_name` to UTC offset minutes |
| Bundle schema versions | A mapping step for bundles of an older bundle schema; only `001_baseline` exists |
| Bundle metadata | ZIP member names and sizes are visible without the password |
| Deletion and assay locks | Document deletion should also take the assay-review lock once an assay write path exists |
| Partial restore | Bundle load only into an empty database; no merge or incremental restore |
| Backup scheduling and off-host copy | Built-in schedule and copy; today host cron and a manual copy |
| Hermes home backup | The Hermes home volume is not part of bundles or backups |
| Job queue | Retries, scheduled jobs, cancelling a running job, more than one worker |
| Cloud deployment | Azure host using the same bundle bootstrap and an OIDC sign-in in front of the app |
