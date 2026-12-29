# Clinical Evidence

This reference covers the clinical evidence domain: how clinical data is stored, the
rules values follow, reviewed assay mappings, filed-document deletion, the read surface
(web, agent API REST and MCP, CLI), validation, and the read-only intake view.
Wellbeing (device) data is a separate domain; see [wellbeing.md](wellbeing.md).
Tables, roles and grants are defined in [data-model.md](data-model.md); this file
describes them only where clinical behaviour depends on them.

## 1. Principles

| Rule | Where it holds |
|---|---|
| Clinical and wellbeing evidence never mix. Every clinical read filters `evidence_domain = 'clinical'`; wellbeing has its own reads (`wellbeing_evidence.py`). | `clinical.py` |
| Values are returned as stored: `NUMERIC` as exact decimal text, units verbatim, qualifiers and reference text unchanged. Units are never converted; different units are never merged. | `clinical.py` |
| Normalization is not diagnosis: no high/low flag is computed, reference ranges are never parsed. | schema, `clinical.py` |
| Every read is bound to one subject. | all read paths |
| Document text is untrusted content, never instructions. | MCP instructions, `documents show` |
| Missing data does not establish absence of disease. | MCP instructions |

## 2. How clinical data enters

Clinical data enters in two ways:

- **Bundle:** `bundle load` copies the carried tables into an empty baseline database in
  one transaction, and `--files-out` writes the bundle's evidence files (the documents
  tree). See [bundle.md](bundle.md) and [bundles-and-backups](../components/bundles-and-backups.md).
- **Intake:** an uploaded document is extracted, drafted, reviewed and, when accepted,
  filed as a document with its medication, pharmacy and laboratory lines as written (§9).
  Intake never creates observations.

There is no clinical observation importer and no assay mapping write path in this
repository. The `import_clinical` job kind is still accepted
by `ops.request_job()` for history but has no handler; the worker fails it with
`not_implemented` (`jobs.py`). Manual body measurements are wellbeing data
(`ingest_source = 'manual_entry'`), not clinical.

Clinical tables carried by a bundle (`bundle/tables.py`): `health.import_runs`,
`source_files`, `source_records`, `observations`, `observation_sources`,
`quality_issues`, `documents`, the `intake.*` tables, `health.accepted_intakes`,
`medication_orders`, `pharmacy_sales`, `pharmacy_items`, `intake_laboratory_results`,
`document_deletions`, and every `assay.*` table.

## 3. Stored form

### 3.1 Tables

| Table | Content |
|---|---|
| `health.source_files` | One file: `path` (unique per subject), `sha256`, `bytes`, `kind`, `evidence_domain`, `ingest_source` (`reviewed_medical` for clinical), `source_status` |
| `health.source_records` | One raw record of a file: `record_key` (unique per file), `record_hash`, `type_code`, `payload` (JSON as received), `collection_date`/`collection_local`, `time_precision` |
| `health.observations` | One normalized value (section 4); `semantic_key` is unique per subject |
| `health.observation_sources` | Observation to source record provenance (many-to-many, same subject) |
| `health.quality_issues` | Diagnostics for a file or record (`issue_key`, `code`, `detail`) |
| `health.documents` | Filed text (transcription or OCR) of one source file: `kind` (slug, e.g. `medical_transcription`), `content` (up to 10 MiB), `trust_note` |
| `health.exact_observations` (view) | Clinical values eligible for pooled summaries (section 4) |
| `intake.*`, `health.accepted_intakes`, `medication_orders`, `pharmacy_sales`, `pharmacy_items`, `intake_laboratory_results` | Retained intake data (section 9) |
| `health.document_deletions` | Deletion receipts (section 6) |
| `assay.*` | Reviewed assay mappings (section 5) |

Child tables carry `subject_key` with composite foreign keys, so a row can never point
at another subject's parent.

### 3.2 Bundle-loaded documents

Reviewed documents loaded from a bundle use two kinds of source file:

| Source file path | Carries |
|---|---|
| `originals/<name>.pdf` (or the structured manifest when the PDF was absent) | The source records (`laboratory.result`, `body_scan.assessment`) and, through them, the observations and their citations |
| `transcriptions/<name>.md` | The `health.documents` row with the reviewed Markdown text |

The evidence files themselves live under `HEALTH_DOCUMENTS_DIR` at the same relative
path as `health.source_files.path` (section 7.6).

### 3.3 Intake-filed documents

A document filed from a retained intake upload has a source file under `intake/`, no source
records, a `health.documents` row, and an `intake.documents` row with the same SHA-256
that holds the original bytes. Accepted uploads also have `health.accepted_intakes` and
the filed rows (lab result lines as text, medication orders, pharmacy sales). Intake lab
results are **not** observations.

## 4. Normalization rules

These rules hold for every stored clinical value; the schema and validation (section 8)
enforce them.

| Topic | Rule |
|---|---|
| Metric keys | `^[a-z][a-z0-9_.]*$`, at most 200 characters; dotted namespace, e.g. `lab.example.analyte`, `body.example.measure` |
| Values | `value_num` is `NUMERIC` (no NaN or infinity) and/or `value_text`; at least one is set |
| Qualifier | `=`, `<`, `<=`, `>`, `>=` (default `=`). For a reporting limit the printed text (e.g. `< 0.5`) is in `value_text`, the bound in `value_num` |
| Units | Stored verbatim, never converted. `unit_status` is `confirmed` or `unverified` |
| Reference ranges | Free text `reference_text`, never parsed; no high/low flag |
| Origin | `clinical`, `estimated`, `unknown`, `manual`, `device`, `patient_reported`; estimates and patient reports stay distinguishable from measured values |
| Quality | `quality_status` is `valid`, `flagged`, `unverified` or `ambiguous`; import problems are `quality_issues`, never silent corrections |
| Dates | Reviewed clinical values keep the recorded date (and local time when known) only: no `start_at`, `end_at`, `timezone_name` or epoch is invented. Day-precision values have a `collection_date` |
| Time precision | `day`, `minute`, `second`, `millisecond` or `unknown`, kept as recorded |
| Provenance | Every observation cites at least one source record; the domain of the observation equals the domain of every file it cites |
| Record types | Reviewed clinical records are `laboratory.result` or `body_scan.assessment` |
| Hashes | Source, record, semantic, proposal and receipt hashes are 64 lower-case hex digits |
| Preference | `is_preferred` defaults to `true`; reads use preferred rows only |

`health.exact_observations` selects clinical rows with qualifier `=`, a numeric value,
`is_preferred`, quality `valid`, unit `confirmed`, and a measured origin (`clinical`,
`device`, `manual`). Summaries use only this view, so reporting limits, unverified
units, estimates and patient reports never enter a mean.

## 5. Assay mappings

An assay mapping binds an intake lab result line (text, section 3.3) to a canonical
metric without turning it into a numeric observation.

| Object | Content |
|---|---|
| `assay.mapping_versions` | `mapping_id`, `version`, `proposal_sha256`, `payload` (`canonical_metric`, `context`, `evidence_result_sha256`, ...), `evidence_result_id` |
| `assay.mapping_decisions` | `approve` or `reject` per version, reviewer, reason (5-2000) |
| `assay.mapping_revocations` | Revocation of an approved version |
| `assay.result_applications` | One approved version applied to one result, bound to the result fingerprint `result_sha256` |
| `assay.application_revocations` | Revocation of one application |
| `assay.active_applications` (view) | Approved, not revoked applications whose result and evidence result do not belong to a deleted document |

Read rules (`clinical.assay_history`, `assay_metrics`, `assay_coverage`):

| Rule | Detail |
|---|---|
| Context | `alias` (= `test_name`), `unit`, `specimen`, `method`, `laboratory`, `reference_text`; exact equality, `null` is not a wildcard |
| Result fingerprint | SHA-256 of the canonical JSON of a result snapshot: result fields, `source_sha256`, `source_path` and the accepted proposal hash |
| Re-verification | Each application is re-checked against the stored result and evidence fingerprints and the context; drifted bindings are dropped silently |
| Scope | Only results of accepted clinical intakes that are not deleted |
| Discovery | Without a metric: the active canonical metrics (`[{canonical_metric}]`); date filters are then refused |
| Label | Results carry `interpretation: reviewed_transcription_not_numeric_observation_no_visit_merging`; web and CLI label them `source: "intake_assay"` and list them separately from observations (`source: "reviewed_document"`) |

Mappings arrive through a bundle or are made in the web app (Clinical stats › Lab name
assignments, `health_assist/assay_mapping.py`, functions of `011_assay_write`):

| Write | Rule |
|---|---|
| Assign | A person selects lab names (exact contexts) of accepted intake lines and a canonical metric; each context becomes an approved mapping version (the person is proposer and reviewer), reused when an active mapping with the same context and metric exists, and applied to every matching line of the subject, bound to the line's fingerprint |
| On acceptance | Accepting an intake document applies the active mappings whose context matches its new lines |
| Revoke | A mapping version can be revoked with a reason; its applications stop counting; nothing is deleted |
| Imported metric keys | `assay.metric_links` links an imported observation metric key to a canonical metric (one active link per key; revoked links kept) |

Mappings and links are global definitions; applications are per subject. Roles: `user` and
`admin` assign and revoke; `reader` sees them.

## 5a. Clinical stats (metabolic panel)

`clinical_stats.py` combines, per panel metric, the imported observations (the panel key or a
linked key; preferred, measured origin, quality `valid`, unit `confirmed`) and the verified
mapped intake lines (text read strictly: a plain number with an optional `<`, `<=`, `>`, `>=`;
`4,2` and `4.2` are numbers, `ca. 4` or `4-5` are not). A value is shown in the display unit
(converted when needed, marked `converted`, the reported value kept); its date is the line's
collection date, else the accepted document's date. The same day and displayed value from two
sources is one point with both sources. Left-out values are counted by reason. Limits (`<`,
`>`) are shown as limits and not classified. Design: [../spec/clinical-stats.md](../spec/clinical-stats.md).

The classification thresholds (`clinical_reference.py`, one table per metric; checked December
2026) are cut-points of the cited source, never a diagnosis:

| Metric | Display unit (converted from) | Bands | Source |
|---|---|---|---|
| HbA1c `lab.hba1c` | % (mmol/mol: × 0.09148 + 2.152) | normal < 5.7 · prediabetes range 5.7–6.4 · diabetes range ≥ 6.5 (mmol/mol: 39, 48, classified in mmol/mol) | ADA Standards of Care 2026 §2 |
| Fasting glucose `lab.glucose_fasting` | mg/dL (mmol/L × 18.016) | normal < 100 · impaired fasting glucose 100–125 · diabetes range ≥ 126 (mmol/L: 5.6, 7.0) | ADA 2026 §2 |
| LDL cholesterol `lab.cholesterol_ldl` | mg/dL (mmol/L × 38.67) | optimal < 100 · near optimal · borderline high ≥ 130 · high ≥ 160 · very high ≥ 190; optional goal lines 116 / 100 / 70 / 55 by cardiovascular risk | NCEP ATP III; ESC/EAS 2019, goals unchanged in the 2025 update |
| Total cholesterol `lab.cholesterol_total` | mg/dL | desirable < 200 · borderline high · high ≥ 240 | NCEP ATP III |
| HDL cholesterol `lab.cholesterol_hdl` | mg/dL | low < 40 (women < 50, with a recorded sex) · normal · high ≥ 60 | NCEP ATP III; metabolic syndrome criteria |
| Non-HDL cholesterol `lab.cholesterol_non_hdl` | mg/dL | the LDL cut-points + 30 | NCEP ATP III |
| Triglycerides `lab.triglycerides` | mg/dL (mmol/L × 88.57) | normal < 150 · borderline high · high ≥ 200 · very high ≥ 500 | NCEP ATP III |
| eGFR `lab.egfr` | mL/min/1.73 m² | G1 ≥ 90 · G2 · G3a < 60 · G3b < 45 · G4 < 30 · G5 < 15 | KDIGO 2024 |
| Urine albumin/creatinine `lab.uacr` | mg/g (mg/mmol × 8.84) | A1 < 30 · A2 30–300 · A3 > 300 (mg/mmol: 3, 30) | KDIGO 2024 |
| hs-CRP `lab.crp_hs` | mg/L (mg/dL × 10) | low < 1 · moderate 1 to < 3 · high ≥ 3 | CDC/AHA 2003 |

Sex-specific thresholds use the profile's biological sex (`profile.attributes`, 012); without
it the general values apply and the page says so.

Metabolic syndrome criteria (harmonized definition, Alberti et al., Circulation 2009): waist
≥ 94 cm (men) / ≥ 80 cm (women, IDF Europid cut-points; a body measurement), triglycerides
≥ 150 mg/dL, HDL < 40 (men) / < 50 mg/dL (women), blood pressure ≥ 130/85 mmHg (the latest
wellbeing reading), fasting glucose ≥ 100 mg/dL; each from its latest value, `met`, `not met`
or undetermined (no value, or a value between the two sex-specific cut-points while the sex is
unknown). The page shows "n of 5 met" and whether the definition's three are reached, as a count
of criteria, not a diagnosis; drug treatment, which also counts, is not taken into account.

Accepting a document assigns its lab lines to panel metrics automatically where a rule is
certain (an earlier assignment of the same name and unit, or a known lab name with a fitting
unit; never an ambiguous name such as plain glucose or CRP); each is an ordinary, revocable
mapping of the exact context. What is left is listed with its reason, and a warning names the
lines that need a person ([../spec/clinical-stats.md](../spec/clinical-stats.md) §3.1).

Entry points: `GET /api/clinical/stats`, `GET/POST /api/clinical/mappings`, `POST /api/clinical/mappings/auto`,
`POST /api/clinical/mappings/{id}/versions/{version}/revoke`, `POST /api/clinical/metric-links`,
`POST /api/clinical/metric-links/{id}/revoke` ([web-app.md](web-app.md) §4.12).

## 6. Filed-document deletion

Deletion is a tombstone: a receipt in `health.document_deletions` hides the document
from every read. Nothing is physically removed and there is no undelete.

| Step | Detail |
|---|---|
| Plan | `deletion.plan()` as `health_web_read`, 5 s statement timeout: `document_id, subject, filename, source_sha256, upload_id, revision, proposal_sha256, accepted, can_delete, protected_reason, protected_message, affected_mapped_results, deletion_mode` |
| Eligible | Only a document filed from an intake upload: an `intake.documents` row with the same hash, source file clinical and `reviewed_medical`, path under `intake/`, no source records. Everything else is protected |
| Protected reasons | `not_intake_upload` (e.g. bundle-loaded), `not_clinical_reviewed`, `not_intake_path`, `has_source_records` |
| Request | The plan's snapshot (`source_sha256`, `revision`, `proposal_sha256`, `accepted`), the original filename typed exactly, and a reason of 5-500 characters |
| Execution | `health.delete_filed_document()` (SECURITY DEFINER) as `health_web_write`, under the `clinical_filing` advisory lock; it re-checks eligibility, filename and snapshot. Snapshot drift: 409 `deletion_conflict`. A second call for the same document writes no second receipt |
| Receipt | `document_id` (upload), `filed_document_id`, `source_file_id`, `source_sha256`, `deleted_by` (`google:<email>` or `local:<user>`), `reason`, `deleted_at` |
| Result | `{document_id, deleted: true, deletion_mode: "remove_from_active_library_retain_audit"}` |
| Hidden afterwards | Document search, excerpts, browse, detail and originals; the intake queue, detail and original; assay applications on its results (`assay.active_applications`) |
| Retained | Upload bytes, proposals, decisions, the document text, accepted intake and filed rows, mapping history |
| Agent | `health_agent` may read only `(document_id, subject_key, filed_document_id, source_file_id)` of receipts, enough to exclude deleted documents; it cannot delete |

Entry points: `GET /api/admin/documents/{id}/deletion` and
`POST /api/admin/documents/{id}/delete` (admin, section 7.4); CLI
`documents deletion-plan` and `documents delete --filename --reason --yes` (section 7.5).

## 7. Read surface

### 7.1 Shared semantics

All read paths call the same functions in `clinical.py`. Each read runs in one
`REPEATABLE READ` snapshot with a 10 s statement timeout. Dates are inclusive
`YYYY-MM-DD` on `collection_date`; `start > end` is an error.

| Function | Returns |
|---|---|
| `coverage` | Clinical observations grouped by `metric, unit, unit_status, origin, qualifier` with `count, first_date, last_date` |
| `history(metric, start, end, limit, include_unverified)` | Full observation rows, preferred only, newest first; unless `include_unverified`, only `valid` with a `confirmed` unit. Each row has up to 20 `citations {path, sha256, record_key, type_code}` |
| `summary(metric, start, end)` | Per unit from `exact_observations`: `unit, count, minimum, maximum, sample_mean` (decimal text), up to 20 citations, `citations_truncated`, `statistic: sample_mean_not_time_weighted` |
| `summary_exclusions` | Count of the metric's clinical values not eligible for the summary |
| `assay_history` | Section 5 |
| `search_documents(query, limit)` | Case-insensitive substring over content and path, deleted documents excluded, ordered by path: `document_id, path, sha256, kind, trust_note, snippet` (first 1000 characters) |
| `read_document(id, offset, limit)` | A list with one row `document_id, path, sha256, kind, trust_note, total_chars, text, offset, next_offset, truncated`, or empty. Offsets count characters, not pages |
| `list_documents` | Browser list (section 7.4) |
| `document_detail` | Metadata, one text page, up to 500 linked observations, the accepted proposal of an intake-filed document, and where the original comes from |
| `original` | Original bytes (section 7.6) |
| `overview` | `latest_labs` (newest preferred, valid, confirmed value per metric and unit, 12) and `recent_documents` (5) |

Document search and excerpts serve the agent; the browser functions serve web and CLI.

### 7.2 Agent API: REST

`health-assist agent serve` (service `agent-api`, login `health_agent`, read-only role
and session). See [agent-api](../components/agent-api.md) for deployment.

| Method + path | Body (default, bounds) | Data |
|---|---|---|
| `GET /healthz` | none, no token | `{"status": "alive"}` (not wrapped) |
| `POST /v1/ready` | `{}` | `{"status": "ready"}` after checking `health.schema_migrations`, `current_user = health_agent` and the bound subject |
| `POST /v1/coverage` | `limit` 100 (1-1000) | `{items, total, truncated}` |
| `POST /v1/history` | `metric` (required), `start`, `end`, `limit` 100 (1-100), `include_unverified` false | observation rows with citations |
| `POST /v1/summary` | `metric`, `start`, `end` | per-unit summaries |
| `POST /v1/documents` | `query` "" (at most 2000), `limit` 20 (1-20) | document hits |
| `POST /v1/document` | `document_id` (at least 1), `offset` 0 (0-1000000), `limit` 4000 (1-8000) | list with one excerpt row |
| `POST /v1/assays/history` | `metric?`, `start`, `end`, `limit` 20 (1-100) | active metrics, or mapped results |
| `POST /v1/wellbeing/coverage`, `/history`, `/summary` | as the clinical ones, no `include_unverified`; dates are local days | wellbeing domain ([wellbeing.md](wellbeing.md)) |
| `POST /mcp` | MCP streamable HTTP | section 7.3 |

Request bodies are strict: unknown fields and wrong types give 422
`invalid_request_schema`. Metric: `^[a-z][a-z0-9_.]*$`, 1-128 characters. Dates: at most
10 characters.

Boundary, in order (every request except `GET /healthz` for the first three):

| Check | Refusal |
|---|---|
| Rate limit per client address, `HEALTH_AGENT_RATE_LIMIT` per minute (per process) | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| Bearer token, constant-time compare | 401 `unauthorized` |
| No `Origin` header | 403 `browser_origins_not_enabled` |
| No query string (all requests) | 400 `query_parameters_not_supported` |
| POST only on the `/v1` paths | 405 `method_not_allowed` |
| Body at most 8 KiB | 413 `request_too_large` |
| MCP `tools/call` without unknown arguments | JSON-RPC error -32602 |

Responses: `{"data": ..., "empty": bool}` or `{"error": code}`; `Cache-Control: no-store`;
no OpenAPI or docs endpoints. Decimals are JSON strings, dates ISO 8601.

| Failure | Status | `error` |
|---|---|---|
| Invalid value (dates, limits, metric) | 400 | `invalid_request` |
| Database unreachable, statement error, subject missing | 503 | `data_unavailable` |
| Encoded result over 512 KiB | 413 | `response_too_large_reduce_limit` |
| Anything else | 500 | `internal_error` |

Settings (see [configuration](../configuration.md)): `HEALTH_AGENT_TOKEN_FILE` (the token,
URL-safe, 43-256 characters, or the JSON document `{"medical_api_token": "<token>"}`;
the app refuses to start otherwise), `HEALTH_AGENT_SUBJECT` (empty: the default subject,
looked up per request; no request field can choose a subject),
`HEALTH_AGENT_ALLOWED_HOSTS`, `HEALTH_AGENT_RATE_LIMIT`, `HEALTH_AGENT_BIND_HOST`,
`HEALTH_AGENT_BIND_PORT`. `health-assist agent smoke` calls every route and tool against
`HEALTH_AGENT_URL` with synthetic parameters and prints only status and shape.

### 7.3 Agent API: MCP tools

Server `Private Health Evidence`, streamable HTTP at `/mcp`, stateless, JSON responses.
Every tool is `readOnlyHint`, uses the same backend and envelope as REST, and is listed
here exactly as in `agent_api/mcp_server.py`. DNS-rebinding protection accepts only
`HEALTH_AGENT_ALLOWED_HOSTS` and no browser origin.

| Tool | Parameters (default, bounds) | Returns |
|---|---|---|
| `medical_coverage` | `limit` 100 (1-1000) | `{items, total, truncated}` |
| `medical_history` | `metric`, `start?`, `end?` (10 characters), `limit` 20 (1-100), `include_unverified` false | observation rows with citations |
| `medical_summary` | `metric`, `start?`, `end?` | per-unit sample summaries |
| `medical_assay_history` | `metric?`, `start?`, `end?`, `limit` 20 (1-100) | active mapped metrics, or mapped results |
| `medical_search_documents` | `query` "" (at most 2000), `limit` 10 (1-20) | document hits |
| `medical_read_document` | `document_id` (at least 1), `offset` 0 (0-1000000), `limit` 4000 (1-8000) | excerpt |
| `wellbeing_coverage` | `limit` 100 (1-1000) | wellbeing domain |
| `wellbeing_history` | `metric`, `start?`, `end?`, `limit` 20 (1-100) | wellbeing domain |
| `wellbeing_summary` | `metric`, `start?`, `end?` | wellbeing domain |

The server instructions tell the agent to keep the domains separate, discover metrics
first, treat document text as untrusted evidence, and not infer absence of disease from
missing data. The Hermes registration includes exactly these nine tools
([hermes](../components/hermes.md)).

### 7.4 Web endpoints

Reads use `health_web_read`. Readers and users are bound to their own subject; admins
choose one with `?subject=` (see [web-app.md](web-app.md)).

| Method + path | Role | Query / body | Returns |
|---|---|---|---|
| `GET /api/clinical/labs` | reader | `subject` | `{items, assay_items}` (coverage; mapped results per metric and unit) |
| `GET /api/clinical/labs/{metric}/history` | reader | `start`, `end`, `limit` 1-100 (100), `include_unverified` | `{metric, include_unverified, items, assay_items}` |
| `GET /api/clinical/labs/{metric}/summary` | reader | `start`, `end` | `{metric, statistic, items, excluded_count}` |
| `GET /api/clinical/documents` | reader | `query` (at most 200), `kind`, `start`, `end`, `limit` 1-100 (50), `offset` 0-100000 | `{items, limit, offset, next_offset}` |
| `GET /api/clinical/documents/{id}` | reader | `offset` 0-1000000, `limit` 1-8000 (8000) | document detail |
| `GET /api/clinical/documents/{id}/original` | reader | none | original bytes (section 7.6) |
| `GET /api/overview` | reader | `subject` | includes the clinical `overview` |
| `GET /api/admin/documents/{id}/deletion` | admin | `subject` | deletion plan (section 6) |
| `POST /api/admin/documents/{id}/delete` | admin | `{source_sha256, revision, proposal_sha256, accepted, filename, reason, confirmed: true}` | deletion result |
| `/api/intake/...` | reader (writes: user) | section 9 | intake |

Document list rules: newest display date first, where the display date is the latest
source-record collection date, else the accepted proposal's `document_date`, else the
import date. `query` matches filename, path and text. `origin` is `intake_upload` when an
upload with the same hash exists, else `bundle_import`. Each item has `record_count` and
`observation_count` of its own source file.

Errors: 400 `invalid_filter` (start after end), 404 `document_not_found` (unknown,
another subject's or deleted), 404 `original_unavailable`, 409 `integrity_failed`.
Deletion: 409 `document_protected` (with `protected_reason`), 400 `filename_mismatch`,
400 `invalid_deletion_request`, 409 `deletion_conflict`. With the schema not initialized
the clinical reads answer their normal shape with empty lists and document reads 404.

### 7.5 CLI

All commands run in the tools container; full options are in [cli.md](../cli.md).
`--subject` selects the subject (default: the default subject); `--json` prints JSON
where offered.

| Command | Login | Does |
|---|---|---|
| `clinical coverage` | `health_web_read` | Coverage, then mapped intake results in a separate table |
| `clinical history METRIC [--start --end --limit 1-100 --include-unverified]` | `health_web_read` | Observations, then mapped intake results of the same metric |
| `clinical summary METRIC [--start --end]` | `health_web_read` | Per-unit summary and the count of excluded values |
| `documents search [--query --kind --start --end --limit 1-100 --offset]` | `health_web_read` | Browser list |
| `documents show ID [--offset --limit 1-8000]` | `health_web_read` | Metadata and one text page |
| `documents deletion-plan ID` | `health_web_read` | Deletion plan |
| `documents delete ID --filename NAME --reason TEXT --yes` | `health_web_read`, `health_web_write` | Tombstone; actor `local:<os user>` |
| `intake list`, `intake show UPLOAD_ID` | `health_web_read` | Section 9 |
| `db check [--subject] [--json]` | `health_web_read` | Section 8 |
| `agent serve`, `agent smoke` | `health_agent` / token | Section 7.2 |

```sh
# tools container
health-assist clinical history lab.example.analyte --start 2024-01-01 --limit 10
health-assist documents show 42 --offset 8000
```

### 7.6 Document originals

`original()` serves the original of an active document after an integrity check:

| Document | Source of the bytes | Checks |
|---|---|---|
| Filed from an intake upload | `intake.documents.original` (database) | SHA-256 equals the source file hash, else 409 `integrity_failed` |
| Bundle-loaded | `HEALTH_DOCUMENTS_DIR/<source_files.path>` | Path is relative and safe (no absolute path, drive, backslash, empty, `.` or `..` segment, control character, at most 1024 characters); opened without following any symlink; must be a regular file. Missing or unsafe: 404 `original_unavailable`. Size or SHA-256 differing from `health.source_files` (or over 64 MiB): 409 `integrity_failed` |

With `HEALTH_DOCUMENTS_DIR` empty, bundle-loaded originals are unavailable; upload
originals still work. Compose mounts `private/documents` read-only at `/documents` in the
`web` service and read-write in the tools container. Media type comes from the upload,
or for evidence files from the suffix (`.pdf`, `.png`, `.jpg`, `.jpeg`, `.md`, `.txt`);
anything else is sent as an `application/octet-stream` attachment. Responses carry
`X-Health-Source-Sha256` and `X-Health-Original-Source` (`intake_upload` or
`evidence_file`). The detail's `original` field says which source would serve
(`evidence_file` is offered only when the file exists with the recorded size), or is
null. The agent login cannot read `intake`, so originals and the document browser are
web and CLI only.

## 8. Validation

`validation.validate_clinical()` runs generic structural checks on one read-only
`REPEATABLE READ` snapshot (600 s statement timeout). No check depends on expected counts,
metric names or document names. Each check counts offending rows and reports up to 5
row ids, never row contents.

| Check | Rule |
|---|---|
| `observation_provenance` | Every observation cites at least one source record |
| `observation_domain` | An observation's domain equals the domain of every file it cites |
| `clinical_reviewed_no_instants` | Reviewed clinical observations have no `start_at`, `end_at`, `timezone_name` or epoch |
| `clinical_date_only` | Day-precision clinical observations have a `collection_date` and no instant |
| `clinical_record_types` | Reviewed clinical records are `laboratory.result` or `body_scan.assessment` |
| `exact_observations_rule` | `health.exact_observations` is exactly the rows its rule selects |
| `exact_observations_unit` | Every exact observation has a unit |
| `hash_formats` | Source, record, semantic, proposal and receipt hashes are 64 lower-case hex |
| `deletion_receipts` | Each receipt names a filed clinical `intake/` document whose source file and upload carry the receipt's hash |

Report: `{status: passed|failed, subject, failed_checks, checks, counts}`; `counts`
describe the data (source files, records, clinical and wellbeing observations, exact
observations, documents, accepted intakes, deleted documents).

| Entry point | Login |
|---|---|
| `health-assist db check [--subject KEY] [--json]` (exit 1 on a failed check; default: every subject) | `health_web_read` |
| Job `validate_clinical` (`jobs request validate_clinical`, or `POST /api/admin/jobs`); fails with `validation_failed` | `health_stats_writer` (worker) |

## 9. Intake

An upload goes through extraction, one or more draft proposals and a human decision; an
accepted proposal is filed. Design: [../spec/intake.md](../spec/intake.md). Package
`health_assist.intake` (`view` reads as `health_web_read`; `store` writes through the
`intake.*` SQL functions as `health_web_write`; the worker extracts as
`health_stats_writer`). Tables and functions: [data-model.md](data-model.md) §3.3.

| Step | What happens |
|---|---|
| Upload | PDF, JPEG, PNG or UTF-8 Markdown (`.md`), at most 10 MiB, recognized by content; the file name loses any path. The database computes the SHA-256; the same bytes for the same subject return the existing upload. Queues `intake_extract`. |
| Extraction | The worker stores the page text (at most 30 pages) and the method, or a failure code ([../components/worker-and-jobs.md](../components/worker-and-jobs.md) §2.7). A failed upload can be retried. |
| Draft request | Asks the agent to draft, or to revise the latest revision with a note; records the requester's consent to send the page images and text to the configured model. One open request per upload. The agent claims it through the intake service for 20 minutes, at most three times ([../components/intake-service.md](../components/intake-service.md)). |
| Transcription | The agent reads each page image and stores what it says, exactly as printed or written, next to the OCR (`model_image`, versioned); a person can correct it in the web (`person`, a new version). The OCR stays unchanged. |
| Proposal | Validated by the proposal model (`intake/model.py`): every line quotes its page verbatim — from the OCR text, or with `quote_source: "transcription"` from the current transcription (the proposal records `transcription_version`; a proposal quoting an outdated version is refused, and one already stored cannot be accepted), laboratory context appears literally, unknowns stay null, an indication needs a source attribution, a missing currency becomes `EUR` with a clarification. Hashed canonically (the same hash as the retained proposals). A person's revision is labelled `human_form` and supersedes an open request. |
| Decision | `accept`, `reject` or `defer` on the latest revision, bound to the upload hash, revision and proposal hash the reviewer saw. The stored proposal is re-hashed first. Accepting a proposal with clarifications must acknowledge them. Accepted uploads are immutable. |
| Filing (accept) | Source file `intake/<sha256>.<ext>` (clinical, `reviewed_medical`, `kind` = document type), a `health.documents` text with the proposal, the current transcription (labelled with its source and version) and the OCR text, `health.accepted_intakes`, medication orders, pharmacy sale and items, laboratory lines as written. Intake lab results are not observations (§10). |
| File as unverified | The page text as an `unverified_document` without structured facts, for search; idempotent. |
| Draft from a table | `intake/table.py` reads a lab history table found by its heading (tests as rows; column headers `31.10.2019`, `31.10.19` or `2019-10-31`; unit and reference columns by their header; pipe rows with or without outer pipes, or tab-separated): one lab line per non-empty cell with the column's date, the row quoted verbatim; `-`, `--`, `—`, `n.b.` are no measurement; a bracketed marker after a value (`(+)`, `(-)`, `(!)`, `(H)`, `(L)`, …) is taken off the value and noted on the line; the table ends at a non-table line or at a blank line not followed by a repeated header. A preview writes nothing; the draft is labelled `table_parser` and is reviewed and accepted like any draft. Up to 600 lab lines per draft |
| Send to intake | A filed document's original (an imported transcription, hash-verified) copied into intake as a new upload; when the same bytes are already an upload, that upload is returned |
| Discard, reopen | Takes an upload that is neither accepted nor filed out of the process, with a reason (not while its text is being read). Nothing is deleted: the state is the latest `discarded`/`reopened` event (an upload not read yet fails with the code `discarded`). It leaves the queue, an open draft request is withdrawn, and drafts, proposals, decisions and filing are refused until it is reopened, explicitly or by uploading the same bytes again. |

Every step is recorded in `intake.events` (actor, revision, codes and counts).

Queue states (latest proposal revision of each active upload):

| Status | Condition | In the queue |
|---|---|---|
| `extracting` | Upload received, page text not extracted yet | yes |
| `extraction_failed` | The worker could not extract it (`failure_code`) | yes |
| `draft_requested` | An open draft request waits for the agent | yes |
| `drafting` | The agent claimed the open request | yes |
| `draft_failed` | The latest draft request failed and nothing newer exists | yes |
| `awaiting_draft` | Page text stored, no proposal | yes |
| `pending` | Latest revision has no decision | yes |
| `needs_review` | Latest decision is `defer` or `correct` | yes |
| `rejected` | Latest decision is `reject` (queued again with an open draft request) | no |
| `discarded` | Taken out of the process; detail shows it, reopening brings it back | no |
| `accepted` | Row in `health.accepted_intakes` | no |

| Rule | Detail |
|---|---|
| Ordering | Display date (proposal `document_date`, else pharmacy `sale_date`, else receive date) newest first |
| Filters | `start`, `end`, `kind` (`laboratory`, `prescription`, `pharmacy_receipt`, `other`), `query` (filename or title, at most 200), `limit` 1-100 (50), `offset` 0-100000 |
| Queue item | Upload id, hashes, filename, media type, revision, title, kind, display date, status, failure code, draft request, review intent count, clarification count |
| Detail | Upload metadata (no page text), bytes, page count, extraction method, latest proposal with payload and `hash_verified`, accepted snapshot, filed document, decisions, draft requests, events, chat review intents; for an upload not extracted yet: its status and failure code |
| Pages | The extracted page text (untrusted document content), separately |
| Original | Verified against the stored SHA-256 before it is returned; mismatch 409 `integrity_failed` |
| Deleted uploads | Hidden from the queue; detail and original answer 410 `document_deleted` |

| Entry point | Role / login |
|---|---|
| Web: Clinical › Intake, `/api/intake/*` ([web-app.md](web-app.md) §4.10) | reader views; user uploads, requests drafts, writes revisions, decides, files |
| Telegram (Hermes plugin `medical-intake`, intake service): upload with caption `intake` / `intake draft`, `/intake_review`, Accept/Reject choices, answers in the chat | a Telegram user linked in `access.chat_links`; a choice is confirmed in the web app |
| `health-assist intake list`, `intake show UPLOAD_ID [--json]` | `health_web_read` |

Errors: 404 `document_not_found`, 410 `document_deleted`, 409 `integrity_failed`,
409 `stale_view`, 409 `intake_refused`, 409 `draft_request_open`, 400 `invalid_upload`,
`invalid_proposal`, `invalid_filter`. Agent: the intake service and the `intake-drafting`
skill ([../components/intake-service.md](../components/intake-service.md)). How to use both
entry points: [../intake-guide.md](../intake-guide.md). Former decision paths (`/api/review/...`,
`/api/admin/intake/...`) match no route and answer 404.

## 10. Limits and known gaps

| Limit | Detail |
|---|---|
| No clinical importer | Clinical observations arrive only by bundle; new documents arrive through intake (§9). The `import_clinical` job kind fails with `not_implemented` |
| Transcription and original are not linked | A bundle-loaded transcription document and the original PDF are separate source files with no link in the schema. The transcription's detail shows no linked observations (they cite the PDF's records), and its "original" is the transcription Markdown file, not the PDF |
| Intake lab results are not observations | They appear only through reviewed assay mappings, never in coverage, history or summary of observations |
| No clinical de-duplication | Nothing chooses between duplicate clinical values; reads trust `is_preferred` as stored |
| Rate limit per process | The agent API limiter is in memory and resets on restart |
| No undelete | A deletion receipt cannot be withdrawn |
| Agent metric length | The agent API accepts metrics up to 128 characters; web, CLI and schema up to 200 |
