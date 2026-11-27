# Clinical Evidence

This file covers the clinical domain: how reviewed medical documents become
cited observations, the bundle/catalog format, normalization rules, reviewed
assay mappings, filed-document deletion, the read surface (REST, MCP, CLI),
validation, and the current document intake flow that will be reworked.
Wellbeing (device) data is out of scope; see [wellbeing.md](wellbeing.md).
Table and role definitions are summarized here only where behavior depends on them; see [data-model.md](data-model.md).

## 1. Lifecycle Overview

```text
 source document (PDF/photo)                  intake upload (PDF/JPEG/PNG/Markdown)
        │ transcribed + reviewed offline              │ extract text (pdf_text / local OCR)
        ▼                                             ▼
 Markdown transcription + structured JSON     draft proposal (agent or operator)
        │ catalog.json with sha256/bytes              │ operator review (CLI or web UI)
        ▼                                             ▼
 documents/ bundle ──import-medical──►  health.source_files / source_records /
                                        observations / observation_sources /
                                        documents / quality_issues
                                              │                  accepted_intakes, medication_orders,
                                              │                  pharmacy_*, intake_laboratory_results
                                              ▼                         │ reviewed assay mapping
                         read tools (reader role): coverage, history,   ▼
                         summary, documents, read_document      medical_assay_history
```

Two separate clinical paths exist:

| Path | Produces numeric `health.observations`? | Read through |
|---|---|---|
| Bundle import (`import-medical`) | Yes, with semantic keys and provenance | `history`, `summary`, `coverage`, documents |
| Intake acceptance | No. Lab results are stored as text rows in `health.intake_laboratory_results` | documents; `assay_history` only after a reviewed mapping is applied |

legacy: app/ingestion/populate.py:33, app/intake/store.py:577

## 2. Bundle and Catalog

### 2.1 Directory layout

The importer reads a root directory (`HEALTH_DATA_DIR`, default `/data`, mounted
read-only from `private/documents`). legacy: app/cli.py:96

| Path | Content |
|---|---|
| `catalog.json` | Manifest of every file with hash and size |
| `transcriptions/*.md` | Reviewed Markdown transcriptions (one per source document, plus one historical summary) |
| `structured/*.json` | Two structured manifests: one body-composition, one laboratory |
| `originals/*.pdf` | Original PDFs, optional per document |

### 2.2 `catalog.json` fields

| Field | Rule |
|---|---|
| `format_version` | Must be `1` |
| `subject_key` | Must be `local` |
| `scope` | Must be `medical_documents_only` |
| `files[]` | `{path, sha256, bytes}`; paths unique, forward slashes, relative, no symlinks; each file's size and SHA-256 re-verified on every read |
| `documents[]` | `{path, source_pdf, kind}`; `kind` is `medical_transcription` or `historical_transcription`; `source_pdf` is `originals/<name>` or `null` |
| `structured[]` | Exactly the two manifest paths |

legacy: app/ingestion/bundle.py:15-59, app/ingestion/stage.py:58-69

**Dataset coupling (must become generic).** The accepted set of files is not
derived from the catalog. `document_pairs()` hard-codes three base transcription
file names and requires exactly six distinct documents (three base + the body
manifest's transcription + one per laboratory report). `read_bundle()` rejects
any file outside this allowlist. legacy: app/ingestion/stage.py:9-29, app/ingestion/bundle.py:32-40

### 2.3 Structured manifests

Body-composition manifest (`schema_version: 1`, `date_precision: "day"`):

| Field | Use |
|---|---|
| `source_pdf`, `source_sha256`, `transcription` | Source binding |
| `reference_policy` | Copied into every observation's flags |
| `metric_definitions{metric: {label, unit, unit_status?, origin, pages, reference?, note?}}` | Per-metric metadata |
| `assessments[]{date, method, device, pages, values{metric: number}}` | One record per assessment |
| `source_issues[]` | Each becomes a quality issue |

Laboratory manifest (`schema_version: 1`): `reports[]` each with `markdown`,
`source_pdf`, `sha256`, `collection_local` (ISO local datetime, **must not** carry
a timezone), `time_precision`, `laboratory`, `report_date`, optional
`page_report_dates{page: date}`, optional `context`, `issues[]`, and `results[]`
each with `metric`, `value`, optional `comparator`, optional `result_text`,
`unit`, `reference`, `page`, `label`, optional `printed_emphasis`, `note`,
`same_measurement_group`, `origin`. legacy: app/ingestion/normalize.py:13-85

### 2.4 Archive export/verify

`python -m app.ingestion.bundle {check|export|verify-archive}`
(wrapped by `scripts/export_bootstrap.py`). Export writes a deterministic
`tar.gz` (mtime 0, mode 0600, members `documents/catalog.json` + catalog files)
plus a `.sha256` sidecar, refuses to overwrite, and refuses output inside the
root. Verify rejects duplicate/absolute/`..`/non-regular members, >1000 members,
>128 MiB total, catalog >1 MiB, noncatalogued or missing members, and size/hash
mismatches. The archive is **not encrypted** (`encrypted: false`).
legacy: app/ingestion/bundle.py:72-134

### 2.5 Legacy staging (not carried over)

`python -m app.ingestion.stage --source DIR` copies the allowlisted Markdown,
manifests and any existing PDFs from an external source folder into
`private/documents`, writes `catalog.json`, and refuses to replace a staged file
whose hash differs. `scripts/bootstrap.py --source` and
`scripts/import_medical.py --source` call it before `bundle check`, then run
`migrate`, `import-medical`, `validate` in the tools container.
legacy: app/ingestion/stage.py:32-74, scripts/bootstrap.py:59-73, scripts/import_medical.py:14-18

**Target (decided):** data (documents, DB contents, secrets) arrives in a
private, password-protected bootstrap bundle restored into an empty baseline
schema. External-folder staging is removed.

## 3. Import Semantics (`import-medical`)

legacy: app/ingestion/populate.py:33-81

| Aspect | Behavior |
|---|---|
| Role | `health_importer` |
| Concurrency | One transaction holding `pg_advisory_xact_lock(72419302)` (same key as intake writes and deletion) |
| Run record | Inserts `health.import_runs` (`running`), sets `completed` with a count summary. A failure rolls back the whole transaction including the run row |
| Source files | Upsert by `path`; if a path already exists with a different SHA-256 the import aborts ("explicit versioned migration required"). `kind` = first path segment |
| Source records | Key `(source_file_id, record_key)`; `record_hash` = SHA-256 of canonical JSON of the payload; a changed hash for an existing key aborts |
| Observations | `semantic_key = sha256(canonical([pdf_sha256, record_key, observation]))` where `observation` includes value, unit, qualifier, origin, reference and the full `flags` object. `ON CONFLICT DO NOTHING`; provenance row in `observation_sources` always ensured |
| Provenance file | Records hang off `originals/<pdf>` when that PDF is in the catalog, else off the structured manifest path |
| PDF/manifest consistency | If the original PDF is present its catalog hash must equal the manifest's `sha256`, else the bundle is rejected |
| Documents | One `health.documents` row per catalog document (full Markdown as `content`, fixed trust note); `ON CONFLICT(source_file_id) DO NOTHING` |
| Quality issues | `issue_key = sha256([file_id, record_id, code, detail])`, deduplicated. Added for every manifest issue, and `original_pdf_unavailable` when a bundle's PDF or a document's `source_pdf` is absent |
| Idempotence | Re-running with an unchanged bundle inserts nothing new; output reports table counts and `new_observations` |
| Columns not set | `evidence_domain`/`ingest_source` take defaults (`clinical`/`reviewed_medical`); `is_preferred` defaults to `true` (no clinical de-duplication logic exists) |

Missing original PDF: import proceeds from the reviewed JSON; each observation
carries `flags.original_pdf_available=false` and a quality issue records the
expected PDF name and hash. legacy: app/ingestion/bundle.py:47-54, app/ingestion/populate.py:49-50

**Known defect:** because `flags.original_pdf_available` and the provenance path
depend on PDF presence, adding a missing PDF later changes semantic keys and
the provenance file, so a re-import would create a second copy of each
observation rather than upgrading it (inferred from code; unverified at runtime).

## 4. Normalization Rules

legacy: app/ingestion/normalize.py

| Topic | Rule |
|---|---|
| Metric keys | Pre-assigned in the manifests (not derived from labels). DB check: `^[a-z][a-z0-9_.]*$`. Convention: dotted namespace, e.g. `lab.example.analyte`, `body.example.measure`. Source label kept in `flags.source_label` |
| Numeric values | Must be finite int/float, not boolean; stored as `NUMERIC` via `Decimal(str(value))` |
| Units | Copied verbatim; **no conversion**. Lab units are `unit_status=confirmed`; body units use the definition's `unit_status`, else `confirmed` if a unit is given, else `unverified`. `raw_unit` is unused for clinical rows |
| Qualifiers | `comparator` ∈ `=`, `<`, `<=`, `>`, `>=` (default `=`); anything else rejects the manifest. For non-`=` results the printed text (e.g. "< 0.5") is kept in `value_text`, the bound in `value_num` |
| Reference ranges | Stored as free text `reference_text`, never parsed; no high/low flag is computed. Printed emphasis kept as `flags.printed_emphasis`. Body references attach only to the latest assessment |
| Origin | Lab default `clinical`; body per definition. Allowed: `clinical`, `estimated`, `unknown`, `manual`, `device`, `patient_reported` |
| Quality | Always `valid` at import; source problems go to `quality_issues` |
| Dates | Body: `collection_date` only, `time_precision=day`, `flags.time_of_day_known=false`. Lab: naive `collection_local` + date, `time_precision` from the report (`day`/`minute`/`second`/`unknown`); timezone-aware input is rejected; `start_at`/`timezone_name` stay NULL; `flags.utc_instant_verified=false` |
| Record keys | Body `body:<date>:<method>`; lab `laboratory:<source_pdf>:<index>:<metric>` |
| Other flags | source pages, source PDF name and hash, report date (per page override), report context, notes, `same_measurement_group` |

`health.exact_observations` (view) = clinical, `qualifier '='`, numeric,
`is_preferred`, `quality_status valid`, `unit_status confirmed`. Summaries use
only this view. legacy: database/migrations/010_huawei_source_ingestion.sql:54

## 5. Assay Mappings

Purpose: bind an **intake** lab result's text (test name + context) to a
canonical metric key `lab.*` without converting it into a numeric observation.
legacy: app/assays.py, database/migrations/017_reviewed_assay_mappings.sql

| Object | Content |
|---|---|
| Context | `alias` (= `test_name`), `unit`, `specimen`, `method`, `laboratory`, `reference_text`; compared by exact equality, `null` is not a wildcard |
| Proposal | `{context, canonical_metric (^lab\.[a-z][a-z0-9_.]*$), evidence_result_id, evidence_result_sha256, rationale}`; hashed canonically |
| Result fingerprint | SHA-256 of a snapshot of the result row incl. source file hash/path and the accepted intake's proposal hash |
| Tables (`assay` schema) | `mapping_versions`, `mapping_decisions`, `mapping_revocations`, `result_applications`, `application_revocations`; view `active_applications` |

Lifecycle (all under `pg_advisory_xact_lock(72419306)`):

| Step | Role | Rule |
|---|---|---|
| `result` / `results DOC_UUID` | reviewer | Inspect a result and its fingerprint; only accepted clinical intakes not deleted |
| `propose --json` | intake | Evidence fingerprint and exact context must match; identical proposal returns existing version; otherwise version+1 |
| `decide --decision approve\|reject` | reviewer | Approve needs `--reviewed-source-context`; only the latest version; once per version; evidence re-checked |
| `apply --result-id --result-sha256` | reviewer | Mapping approved and not revoked; result fingerprint and context must match; one active application per result |
| `revoke` / `revoke-application` | reviewer | Append-only revocation; returns up to 100 affected result ids |
| `history [--metric]` | reader | Without metric: list active canonical metrics. With metric: applied results, re-verified against stored fingerprints and context, silently dropping drifted ones |

Actor is `operator:<HEALTH_REVIEWER_ID or $USER>`; reasons 5–2000 chars.
Invocation is `python -m app.assays …` in the tools container (per legacy docs; unverified).
Results are labelled `reviewed_transcription_not_numeric_observation_no_visit_merging`.
legacy: app/assays.py:119-278

## 6. Filed-Document Deletion

Soft deletion with audit; only via the web backend.
legacy: app/document_deletion.py, database/migrations/018_filed_document_deletion.sql

| Step | Detail |
|---|---|
| Preview | `GET /api/browse/documents/{id}/deletion` → `document_id, source_sha256, filename, revision, proposal_sha256, accepted, can_delete, affected_mapped_results, deletion_mode` (role `reviewer_ui`, 5 s timeout) |
| Delete | `POST /api/browse/documents/{id}/delete` with the preview snapshot + `filename` (must equal the original) + `reason` (5–500) + `confirmed: true`; JSON only, ≤4 KiB, rate-limited |
| Execution | Locks 72419302 and 72419306, calls `SECURITY DEFINER health.delete_filed_document(...)`; any snapshot drift → 409 |
| Eligible | Only documents filed from an intake upload: path `intake/…`, clinical, `reviewed_medical`, no `source_records`. Bundle-imported documents are protected |
| Receipt | Row in `health.document_deletions` (upload id, filed document id, source file id, source hash, `deleted_by`, `reason`, `deleted_at`); response `{document_id, deleted: true, deletion_mode: "remove_from_active_library_retain_audit"}` |
| Hidden afterwards | Document search/read (REST/MCP), web browse, intake reads and proposals (`require_active`), assay sources, `assay.active_applications` |
| Retained | Original bytes in `intake.documents`, proposals, decisions, `health.documents` content, accepted intake rows, lab result rows, mapping history |
| Permissions | EXECUTE for `health_reviewer_ui` and `health_reviewer`; `health_reader` may read only `(document_id, source_file_id)` of deletions; no agent path |

There is no undelete.

## 7. Read Surface

All read functions use role `health_reader` (connection forced
`default_transaction_read_only=on`, 15 s statement timeout).
legacy: app/database.py, app/medical_tools.py

### 7.1 Shared semantics

| Function | Returns |
|---|---|
| `coverage()` | Clinical observations grouped by `metric, unit, unit_status, origin, qualifier` with `count, first_date, last_date` |
| `history(metric, start, end, limit, include_unverified)` | Full observation rows (`SELECT *`, incl. `flags`), preferred only; unless `include_unverified`, only `valid` + `confirmed`. Newest first. Each row has up to 20 `citations {path, sha256, record_key, type_code}` |
| `summary(metric, start, end)` | Per unit from `exact_observations`: `count, minimum, maximum, sample_mean`, up to 20 citations + `citations_truncated`, `statistic: sample_mean_not_time_weighted` |
| `documents(query, limit)` | Case-insensitive substring over content and path, excluding deleted: `document_id, path, sha256, kind, trust_note, snippet` (first 1000 chars) |
| `read_document(id, offset, limit)` | Character slice: `text, total_chars, offset, next_offset, truncated` plus path, hash, kind, trust note |
| `assay_history(...)` | See §5 |

Dates are inclusive `YYYY-MM-DD` on `collection_date`; `start > end` is an error.

### 7.2 REST (medical API, `legacy: app/api.py`)

Authentication: one bearer token (file secret, URL-safe, 43–256 chars, constant-time compare). Every non-health request: rejected with 401 without a valid token, 403 if an
`Origin` header is present, 429 beyond 120 requests/60 s (process-global), 400
if any query string, 405 for non-POST on listed paths, 413 if body >8 KiB or
response >512 KiB, 422 on schema errors (`extra='forbid'`, strict types).
Responses: `{"data": ..., "empty": bool}`; errors `{"error": code}` (400
`invalid_request`, 503 `data_unavailable`, 500 `internal_error`).
`Cache-Control: no-store`. No OpenAPI/docs endpoints.

| Method + path | Body (defaults, bounds) | Data |
|---|---|---|
| `GET /healthz` | – (no auth) | `{"status":"alive"}` (not wrapped) |
| `POST /v1/ready` | `{}` | `{"status":"ready"}` after checking migrations table and `current_user = health_reader` |
| `POST /v1/coverage` | `limit` 100, 1–1000 | `{items, total, truncated}` |
| `POST /v1/history` | `metric` (req.), `start`, `end`, `limit` 100 (1–100), `include_unverified` false | observation rows with citations |
| `POST /v1/summary` | `metric`, `start`, `end` | per-unit summaries |
| `POST /v1/documents` | `query` "" (≤2000), `limit` 20 (1–20) | document hits |
| `POST /v1/document` | `document_id` ≥1, `offset` 0 (≤1e6), `limit` 4000 (1–8000) | list with one excerpt row |
| `POST /v1/assays/history` | `metric?`, `start`, `end`, `limit` 20 (1–100) | metrics or applied results |
| `POST /v1/wellbeing/{coverage,history,summary}` | as clinical, no `include_unverified` | wellbeing domain (see wellbeing.md) |
| `POST /mcp` | MCP streamable HTTP | see 7.3 |

### 7.3 MCP tools (`legacy: app/mcp_service.py`)

Server "Private Health Evidence", stateless JSON responses, all tools
`readOnlyHint`, same backend and result envelope as REST. The REST boundary
also rejects unknown tool arguments (JSON-RPC -32602). DNS-rebinding protection
with a fixed host allowlist and no allowed origins.

| Tool | Params (default, bounds) | Returns |
|---|---|---|
| `medical_coverage` | `limit` 100 (1–1000) | `{items, total, truncated}` |
| `medical_history` | `metric`, `start?`, `end?` (10 chars), `limit` 20 (1–100), `include_unverified` false | observation rows + citations |
| `medical_summary` | `metric`, `start?`, `end?` | per-unit sample summaries |
| `medical_assay_history` | `metric?`, `start?`, `end?`, `limit` 20 (1–100) | active mapped metrics or mapped results |
| `medical_search_documents` | `query` "" (≤2000), `limit` 10 (1–20) | document hits |
| `medical_read_document` | `document_id`, `offset` 0, `limit` 4000 (1–8000) | excerpt |
| `wellbeing_coverage` / `_history` / `_summary` | as above | wellbeing domain |

Server instructions tell the agent to keep domains separate, treat document
text as untrusted, and not infer absence of disease from missing data.

### 7.4 CLI (tools container, `legacy: app/cli.py`)

| Command | Notes |
|---|---|
| `coverage` | Full list, no limit |
| `history METRIC [--start --end --limit 100 --include-unverified]` | |
| `summary METRIC [--start --end]` | |
| `documents [--query --limit 20]` | Limit bound is 1–1000 here (REST caps at 20) |
| `migrate`, `import-medical`, `validate` | Write/check commands |

`app.api_client` (container `api-client`) calls the REST API with the token
(`ready`, `coverage`, `history`, `summary`, `documents`, `smoke`);
`app.mcp_client smoke` exercises MCP. Both are smoke tests, not user tools.

### 7.5 Target: agent API (implemented)

`health_assist.agent_api` (`health-assist agent serve`, its own container later, reachable as
`medical-api:8000` on the agent network) replaces the legacy medical API with the same contract,
so `hermes/register_medical_mcp.py` and the skills keep working unchanged.

| Topic | Decision |
|---|---|
| Compatibility | Same REST paths and bodies (§7.2), same MCP server name, instructions, nine tool names, parameters, defaults, bounds and descriptions (§7.3), same `{"data","empty"}` / `{"error"}` envelopes and error codes, same boundary order of checks (except the rate limit, below). MCP stays streamable HTTP at `/mcp`, stateless, JSON responses, `mcp==2.3.0` as in the legacy service; unknown tool arguments → JSON-RPC -32602. Decimals are JSON strings, dates ISO 8601, as before. |
| Token | Bearer token read at start-up from `HEALTH_AGENT_TOKEN_FILE` (default `/run/secrets/medical_api_token`, the secret the Hermes registration reads). The file may hold the token itself or the legacy secret document `{"medical_api_token": "<token>"}` (`private/secrets/medical_api_token.json`, carried by bundles), so one secret serves both sides. URL-safe, 43–256 characters, else the app refuses to start; constant-time compare. `GET /healthz` is the only route without a token. |
| Subject | Every read is bound to `HEALTH_AGENT_SUBJECT`, or when unset to the subject that is the default at request time. No request field can choose a subject (unknown fields are refused). If the configured subject does not exist, reads and `/v1/ready` answer 503 `data_unavailable`. |
| Login | Connects only as `health_agent` (read-only role and session); `/v1/ready` checks `current_user = health_agent` (legacy: `health_reader`), the schema and the bound subject. `health_agent` cannot read `intake`, so originals and the document browser stay web/CLI only. |
| Rate limit | Per client address (legacy: one process-global window): `HEALTH_AGENT_RATE_LIMIT` requests per minute (120), checked before the token so token guessing is throttled too; 429 `rate_limit_exceeded`, `Retry-After: 60`. Per process, reset on restart. |
| Host check | MCP DNS-rebinding protection uses `HEALTH_AGENT_ALLOWED_HOSTS` (default the legacy list `medical-api:8000, medical-api, localhost:8000, 127.0.0.1:8000`) and allows no browser origin; REST requests with an `Origin` header get 403. |
| Reads | Shared with the web app (`clinical.py`): coverage/history/summary/documents/excerpts/assay history keep the legacy semantics (§7.1), scoped to the subject; deleted documents are hidden by source file or filed document id. History rows are the full observation rows of the baseline schema (columns differ from legacy where the baseline renamed or added them, e.g. `subject_key`). |
| Wellbeing tools | `wellbeing_coverage/history/summary` keep their contract. Fixed: the legacy summary joined provenance links before aggregating, so an observation with several source records was counted and averaged once per link; now `sample_count`, min/max and the mean count each observation once and `source_file_count` is counted separately. As before, only observations with provenance are summarized. |
| Smoke | `health-assist agent smoke` calls every REST route and MCP tool against `HEALTH_AGENT_URL` with synthetic parameters (non-existent metric names, empty query, limit 1) and the refusal cases, and prints only status and shape (keys, types, list lengths), never values or the token; exit 1 on any failure. It replaces `app.api_client smoke` and `app.mcp_client smoke`, which hard-coded the owner's metric names. |
| Not ported | The intake API paths that shared the legacy boundary (`/v1/upload`, `/v1/file-unverified`, `/v1/review-card`, `/v1/review-intent`) belong to the intake rework; this service answers them like any unknown path. |

## 8. Validation (`validate`)

legacy: app/cli.py:17-54. Runs as `health_reader`; also invoked by the web
operations jobs `validate_medical` and `import_medical` (legacy: app/operations.py:90-104).

| Check | Generic? |
|---|---|
| `source_files` count = catalog files + accepted intakes | Generic intent, but fails once any document was filed as unverified (it adds a source file and document without an accepted intake) (inferred; unverified at runtime) |
| `documents` count = catalog documents + accepted intakes | Same caveat |
| Every catalog file present with matching SHA-256 | Yes |
| Observation, record and provenance counts match the bundle | Yes |
| No observation without provenance | Yes |
| Reviewed-medical record types only `laboratory.result`, `body_scan.assessment` | Yes (for current formats) |
| No clinical observation has `start_at`/`timezone_name` | Yes |
| Total observations with `qualifier <> '='` equals a fixed number (counts **all** domains) | **Dataset-specific** |
| Per-bundle values, units, qualifiers, dates match the manifests | Yes |
| A named metric has an empty summary; another named metric's mean equals its only manifest value; its history has citations | **Dataset-specific** |
| Accepted-intake documents count | Yes |
| Connected role is `health_reader` | Yes |

All checks are Python `assert` statements (silently skipped under `python -O`)
and fail with a bare `AssertionError` mapped to a generic message. The API and
MCP smoke tests also hard-code metric identifiers and a search term from the
owner's dataset (legacy: app/api_client.py:28-51, app/mcp_client.py:15-42).

## 9. Current Intake (to be reworked)

### 9.1 Components

| Component | Role | DB role |
|---|---|---|
| `intake-api` (port 8001, compose profile `intake`) | REST `/v1/upload`, `/v1/file-unverified`, `/v1/review-card`, `/v1/review-intent`; MCP tools `intake_find_document`, `intake_recent_uploads`, `intake_read_page`, `intake_propose`. Same boundary as the medical API with its own token, 30 req/min, 14 MB body | `health_intake` |
| `intake-operator` CLI (`app.intake.cli`) | `pending`, `receive PATH --consent-configured-model`, `source`, `propose --json`, `review`, `original --output`, `decide` | `intake` (receive/propose/source), `reviewer` (review/pending/decide/original) |
| Hermes plugin `medical-intake` | Telegram: upload with the fixed consent caption, "File as unverified" button, `/intake_review UUID` card with Accept/Reject buttons (records intent only). Allowed users from `TELEGRAM_ALLOWED_USERS`, private chats only | via intake-api token |
| Hermes skill `document-intake` | Instructs the agent to resolve the upload, read pages and submit a proposal via the intake MCP tools | – |
| Web UI review | `GET /api/review/queue`, `GET /api/review/documents/{uuid}`, `…/original`, `POST …/decision` (accept/reject only; accept requires `original_reviewed`) | `health_reviewer_ui` |
| Web UI browse | `GET /api/browse/documents`, `/{id}`, `/{id}/original`, deletion (§6) | `health_reviewer_ui` |

legacy: app/intake/api.py, app/intake/cli.py, hermes/plugins/medical-intake/__init__.py, app/reviewer_api.py:413-533

### 9.2 Extraction

Accepted originals: PDF, JPEG, PNG, UTF-8 Markdown (`.md`), ≤10 MiB; DOCX and
encrypted PDFs rejected; ≤30 pages, ≤30 000 chars/page. PDF pages use embedded
text, falling back per page to `pdftoppm` render + Tesseract (`deu+eng`);
images are EXIF-rotated, capped at 20 MP and downscaled to 2500 px. Markdown is
split into 30 000-char sections. Runs in a subprocess with 120 s timeout.
`extraction_method` ∈ `pdf_text`, `local_ocr`, `pdf_text_and_local_ocr`,
`markdown_text`. No LLM is called by the backend; structuring is done by the
agent's configured model (consent string `configured_model_for_this_document`)
or by an operator-written JSON. legacy: app/intake/extract.py

### 9.3 Proposal model

`IntakeProposal`: `document_type` ∈ `laboratory`, `prescription`,
`pharmacy_receipt`, `other`; `document_date`, `title`, `summary`,
`patient_name` (exact or user-authorized partial match), `medications[]`
(drug, strength, formulation, dose, route, schedule text, dates, indication +
`indication_source`), `pharmacy` (sale date, name, currency + `currency_source`,
total, `items[]`), `laboratories[]` (test name, collection date, `result_text`,
unit, reference text, optional specimen/method/laboratory/accession),
`clarifications[]`, `extraction_model`. Every candidate carries `page`,
`source_text` (must occur verbatim on that extracted page) and `uncertainties`.
Missing pharmacy currency defaults to EUR with a recorded clarification unless
marked ambiguous. legacy: app/intake/models.py, app/intake/store.py:127-192

### 9.4 States and tables

| State (web queue) | Condition |
|---|---|
| `awaiting_draft` | Upload stored, no proposal |
| `pending` | Latest revision has no decision |
| `needs_review` | Latest decision `defer` or `correct` |
| `rejected` | Latest decision `reject` (hidden from the queue) |
| `accepted` | Row in `health.accepted_intakes` (immutable) |
| filed unverified | `health.documents` kind `unverified_document`, path `intake/<sha256>.<ext>`, no structured rows |

Tables: `intake.documents` (original bytes, pages, sha256 unique),
`intake.proposals` (revision, hash), `intake.decisions` (accept/reject/defer/correct,
reviewer, reason, `clarifications_acknowledged`), `intake.review_cards` (30 min
expiry, bound to Telegram user) and `intake.review_intents`;
on accept: `health.accepted_intakes`, `health.source_files` (kind =
document type), `health.documents` (title + proposal JSON + extracted pages),
`health.medication_orders`, `health.pharmacy_sales`/`pharmacy_items`,
`health.intake_laboratory_results`.

Rules: all writes take lock 72419302; decisions require the exact latest
source hash, revision and proposal hash; original and proposal hashes and
evidence quotes are re-verified at decision time; accept is blocked by
unresolved clarifications unless explicitly acknowledged; a revision marked
`reject`/`correct` cannot later be accepted; Telegram intents are never final
(the response contains the operator CLI command to run).
legacy: app/intake/store.py:459-612

## 10. Known Issues and Target Changes

| Item | Status |
|---|---|
| Replace external-folder staging with password-protected bootstrap bundle into empty baseline schema | **Target (decided)** |
| Web-first intake replacing the Hermes/CLI split | **Target (decided, later)**; §9 is the reference |
| Web "Lab results" screen (metric list from `coverage`, history/trend from `history`, reference text and qualifiers shown verbatim, citations) using existing read queries | **Target (decided)** |
| Web "Clinical stats" section | **Target (design pending)** |
| Hermes/MCP tool surface unchanged | **Done** (agent API, §7.5) |
| Remove hard-coded document names and six-document count from bundle reading; derive the allowlist from the catalog | Proposed |
| Replace `assert`-based `validate` with explicit checks returning a structured report | Proposed |
| Remove dataset-specific checks (fixed qualifier count, named metrics) from `validate` and smoke tests; use synthetic fixtures | Proposed |
| Make validate counts account for unverified filings and deletions | Proposed |
| Exclude mutable flags (`original_pdf_available`) from the semantic key, or define an upgrade path when an original appears | Proposed |
| Decide whether accepted intake lab results should produce numeric observations (today they never do) | Proposed (open) |
| Encrypt the export archive or fold it into the protected bundle | Proposed |
| Rate limiter is per-process and global, not per client | **Done** (agent API: per client address, §7.5) |
