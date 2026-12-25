# Backlog

Open work, one line per item; partly done items say so. Current behaviour is described in
[design.md](design.md) and the references.

## Data intake

| Item | Notes |
|---|---|
| Intake rework | In progress ([spec/intake.md](spec/intake.md)): write path, extraction job, proposal model, web API and Intake page, discard, transcription from page images, intake service, the intake-drafting skill and the Telegram flow (uploads, chat links, review cards, confirm-in-web) done; see the review items below |
| Intake review: usability (from first real use) | Done: answers per open question, revision history with changes, answered/still-open state per question, "revision N from the agent is ready" banner and a "new revision" mark in the queue ([spec/intake.md](spec/intake.md) §6.5). Next: test with real documents and collect what is still unclear |
| Intake conventions in the profile | Per-person, private (database, backups; never Git): e.g. the correct spelling of the person's name (enables `user_authorized_partial_match` for misspelled names), recurring pharmacy or laboratory names; edited in Profile; given to the agent at claim time as the person's instructions, not evidence; "remember for future documents" next to an answer. Generic rules (e.g. the EUR default) stay reviewed repository code |
| Intake drafting trigger (decide) | Decided for now: (a) the schedule runs every minute (`intake-drafting` cron, gated by `agent/scripts/intake_pending.py`; up to a minute of delay, the model runs only when open requests change), plus `/intake_drafting`. Later, if a minute is too slow: (b) push: `intake.request_draft()` sends `NOTIFY`, the intake service listens and posts an HMAC-signed request to a Hermes webhook route (`platforms.webhook`, route option `cron_job`) on the agent network, which runs the job at once; the schedule stays as a fallback. (b) needs a `hermes_webhook_secret`, the Hermes route in the registration, and a check of the signing format of Hermes v0.22.2. The web backend never talks to Hermes in either |
| Import of new device exports | Designed fresh against the current schema; applies the wellbeing defaults, re-import as upsert by source and time range, summary report; uses the midnight split of [reference/wellbeing.md](reference/wellbeing.md) §3.3 |
| Apple Health blood pressure pairing | Next, before the switch to Pro. Apple Health sends systolic and diastolic as separate samples, so today every Apple Health reading counts as `unpaired_or_invalid` ([reference/wellbeing.md](reference/wellbeing.md) §4.4): stored, never shown. Pair them in the derivation (`bp-v3`), not at import: the two samples can arrive in different batches. This needs a migration, because the trigger `wellbeing.validate_bp_measurement()` accepts only pairs from one source record. Pair by source app, device and identical start and end, exactly one of each, 0 < diastolic < systolic; anything else stays unpaired and counted. Synthetic tests first; confirm on the first real Pro batches with the proof-of-concept summary check "blood pressure pairing by (source, start, end)" ([spec/apple-health-sync.md](spec/apple-health-sync.md) §5). Stored batches are kept verbatim, so readings synced before the pairing exists are re-derived, not lost |
| Switch PulsHealth to Pro (`full` tier) | Pro is bought (2026-12); the tier in Admin › Device sync stays `free` until the prerequisites are met. Prerequisites: "Apple Health blood pressure pairing"; on the free tier, a day with Tailscale off and the phone untouched still delivers batches (background upload with VPN On Demand); a few nights of sleep and days of steps match the Huawei Health app. Actions at the switch: buy Pro in PulsHealth; Admin › Device sync tier → `full`; "New token" and scan the new pairing code (the code carries the type list); sync start date in PulsHealth = the last Huawei export date (no backfill of exported periods); watch the first batches (Admin › Device sync counts, `stats status`), check that BP readings pair and that samples per type and day fit the storage estimate ("Device data storage size"). Requested but not mapped yet (stored, not imported): lean body mass, workouts. Spec: [spec/apple-health-sync.md](spec/apple-health-sync.md) §2 |
| Device data from several channels | Partly done (Apple Health import, [spec/apple-health-sync.md](spec/apple-health-sync.md) §8): every source app is its own series, nothing is pooled, activity auto choice ranks the iPhone last. Still open: admin-managed stream mapping and per-metric priority, export-vs-sync precedence (sync identifiers vs Huawei export record ids). Weight: the scale app writes only to Apple Health and Huawei Health no longer gets weight, so there is one weight stream. Original item: Huawei exports and Apple Health sync carry the same measurements; other apps (e.g. a scale app) write to Apple Health too. Named measurement streams map (channel, source app, device) to one stream, managed by the admin in the web app like lab name assignments; unmapped sources are stored but excluded from derived stats until approved. Per stream, metric and local day the Huawei export wins when it has data, otherwise Apple Health; the choice is rebuilt at each refresh in a derived selection table with the reason, raw rows are never changed. Different streams are never pooled or summed (steps). Stream priority per metric, set by the admin: the primary stream wins every local day it has data; a lower stream is used only for a day the primary has none (e.g. watch not worn), marked as fallback; never mixed within a day. Decided default: the watch (Huawei Health) over the iPhone for steps and active energy, since the watch is worn all day and the phone only sometimes. Depends on "Import of new device exports" |
| Device data storage size | Measured with synthetic data at the free-tier volume: about 1.0 GB per person and year, about 0.8 GB since the evidence links of synced activity are gone (016). Decided: keep every sample (no hourly aggregates). Avoid growth: no Apple Health backfill of the period an export covers; sync only used types; raw record payload keeps only metadata not already in columns. Daily compressed blocks for dense heart rate and SpO₂ only if measurements show the need. No pruning of raw copies |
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
| Log time zone | Service logs and tools progress lines are stamped in UTC (containers have no zone). Optional: local time via a setting plus tzdata in the image |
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
| Backup scheduling and off-host copy | Backups are made by hand, before every schema change; no schedule and no second copy yet. First decide where copies go and how many are kept, then schedule; also a warning in Admin › Operations when the last backup is too old |
| Hermes home backup | The Hermes home volume is not part of bundles or backups |
| Hermes tool limits | Low priority: private single-person deployment, documents are mostly own scans. Hermes reads untrusted document text and images while it has shell tools and the read token of the health record, so a manipulated document could make it act on instructions hidden in the text. Disable the tools the skills do not need (shell, file writes, web), at least for the `intake-drafting` run; check that the monitor script and the skills still work |
| Hermes outbound traffic | Low priority, same reasoning. `model_egress` allows any destination, so data read by a manipulated run could leave the host. Restrict it to the LLM provider and Telegram (e.g. an allowlisting forward proxy) |
| Hermes tokens per task | Low priority, same reasoning. The drafting run does not need the medical read token; separate it from the question-answering agent. Revisit all three Hermes items before a second person, documents from strangers, or access from the internet |
| Job queue | Retries, scheduled jobs, cancelling a running job, more than one worker |
| Cloud deployment | Azure host using the same bundle bootstrap and an OIDC sign-in in front of the app |
