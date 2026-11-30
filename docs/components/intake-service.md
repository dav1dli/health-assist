# Intake Service

The agent's only write path: Hermes drafts intake proposals here for draft requests that a
person made in the web app. Design: [../spec/intake.md](../spec/intake.md) §6; the intake
process and its rules: [../reference/clinical.md](../reference/clinical.md) §9.

## 1. Responsibility

- Serve the Telegram plugin: uploads, review cards and Accept/Reject choices of Telegram users
  linked in `access.chat_links` (010); a choice decides nothing.
- Serve the `intake-drafting` skill: list open draft requests, claim one (lease of 20 minutes,
  at most three attempts), give the OCR text and the page images of that upload, store the
  transcription read from the images and the proposal, or close the request with a code.
- Nothing else. It cannot decide, accept, reject, file, upload, or read filed documents,
  observations or principals. Every read of document content and every write is bound to a
  request the agent has claimed. Requests of every subject are served: each was made, with
  consent, by a person allowed to act for that subject.

## 2. Interfaces

| Method + path | Purpose |
|---|---|
| `GET /healthz` | No token: `{"status": "alive"}` |
| `POST /v1/pending` | `{}` → open request ids, their document ids and creation time (the scheduled check prints the request ids; the Telegram plugin waits for its upload) |
| `POST /v1/chat/upload` | Telegram plugin: `{telegram_user_id, filename, content_base64, consent}` (≤ 15 MiB) → the stored upload; with `consent` a draft request follows once the text is read |
| `POST /v1/chat/review-card` | `{telegram_user_id, document_id}` → the latest revision as a card (valid 30 minutes) |
| `POST /v1/chat/review-intent` | `{telegram_user_id, card_id, choice: accept\|reject}` → recorded choice (decides nothing) |
| `POST /mcp` | MCP streamable HTTP, server "Health Intake Drafting" |

| MCP tool | Arguments | Result |
|---|---|---|
| `intake_pending_drafts` | `limit` 1-10 | Open requests, oldest first: id, upload id, file name, media type, page count, base revision, note (no content) |
| `intake_claim_draft` | `request_id` (optional) | Claims the given or oldest open request: file name, type, page count, whether page images exist, note, base proposal when revising, current transcription version; empty when none |
| `intake_read_page` | `request_id`, `page` | OCR text of the page and the current transcription of it |
| `intake_page_image` | `request_id`, `page`, `part` (`whole`, `top`, `bottom`) | A text block and the page as PNG (`whole`: long edge 2000 px; `top`/`bottom`: the upper/lower 55 % rendered at 3000 px) |
| `intake_transcribe` | `request_id`, `pages` (one text per page, ≤ 30 000 characters each), `model` | New transcription version (`model_image`) |
| `intake_propose` | `request_id`, `proposal`, `expected_revision` | Validated against the OCR text and the current transcription (quote sources, intake/model.py) and stored as the next revision; completes the request |
| `intake_fail_draft` | `request_id`, `code` (`unreadable`, `not_a_medical_document`, `needs_clearer_original`) | Closes the request |
| `intake_recent_uploads` | `limit` 1-20 | Recent uploads with the latest draft's revision, title, kind and open questions (no text): finds the document a person talks about in the chat |
| `intake_request_revision` | `document_id`, `note` | A revision request with the person's words, only for an upload whose drafting was already requested |

Results use the agent API envelope (`{"data", "empty"}`); a refusal the agent can act on is
`{"error", "message"}` (e.g. `intake_refused` "the draft request is not claimed by this
agent", `invalid_proposal` "a quote does not appear verbatim on page 1 (OCR text)").
Messages never contain document content.

Boundary (the agent API's, `agent_api/app.py` `Boundary`): rate limit per client address
(`HEALTH_INTAKE_RATE_LIMIT`), bearer token compared in constant time, no `Origin`, no query
string, POST only on `/v1`, body ≤ 600 KiB (`/v1/chat/upload` ≤ 15 MiB), unknown MCP arguments refused (-32602); MCP
DNS-rebinding protection with `HEALTH_INTAKE_ALLOWED_HOSTS`. No OpenAPI or docs endpoints.

Page images and untrusted bytes: rendering (`pdftoppm`, Pillow) runs in a child process with the
extraction limits (`intake/render.py`).

## 3. Configuration

| Setting | Default | Meaning |
|---|---|---|
| `HEALTH_INTAKE_TOKEN_FILE` | `/run/secrets/medical_intake_token` | Bearer token, shared with Hermes |
| `HEALTH_INTAKE_BIND_HOST`, `HEALTH_INTAKE_BIND_PORT` | `127.0.0.1`, `8001` | Listen address (Compose: `0.0.0.0:8001`) |
| `HEALTH_INTAKE_ALLOWED_HOSTS` | `intake:8001,intake,localhost:8001,127.0.0.1:8001` | MCP `Host` allowlist |
| `HEALTH_INTAKE_RATE_LIMIT` | `240` | Requests per client address per minute |
| `HEALTH_DB_INTAKE_AGENT_PASSWORD_FILE` | `/run/secrets/postgres_intake_agent_password` | Login `health_intake_agent` |

Compose service `intake` (always on; networks `database` and `agent`; 768 MB memory; health
check on `/healthz`). Login `health_intake_agent` (statement timeout 30 s): SELECT on
`intake.documents`, `proposals`, `draft_requests`, `transcriptions` and the document ids of
accepted and deleted uploads; EXECUTE on `intake.claim_draft`, `fail_draft`,
`agent_transcribe`, `agent_propose`, `is_discarded`, `latest_transcription`
([../reference/data-model.md](../reference/data-model.md) §4.2).

## 4. How to run and test it

```sh
# host: Compose runs it; check it from the hermes container after registration
docker compose exec hermes hermes mcp test intake
```

Hermes side (registration, skill, schedule): [hermes.md](hermes.md) and
[../deployment-local.md](../deployment-local.md) §8.

| Test | Covers |
|---|---|
| `tests/backend/test_intake_service.py` | The agent path over HTTP and MCP (pending, claim, page text and image, transcribe, propose, refusals), then a person's correction blocking the outdated revision; the login cannot decide or read filed documents; the boundary |
| `tests/db/schema_009_checks.sql` | Grants of `health_intake_agent`, claim and lease rules, transcription versions, stale-transcription refusal, filing with the transcription |
| `tests/backend/test_intake_chat.py` | Telegram: link commands, upload with consent → draft request after extraction → draft → card → choice → confirmation in the web; unlinked users, bad base64, no drafting without consent, unlinking |
| `tests/agent/test_agent_material.py` | Registration tools match the service, the skill names every tool and rule, the pending check script |

## 5. Limits

- The service trusts its token: anything that holds it acts as the agent (`agent:hermes`).
  It can only draft, and a person accepts.
- The agent's model sees page images only if it is vision-capable (or Hermes has an auxiliary
  vision model); otherwise it drafts from the OCR text.
- Requests are served for every subject; there is no per-subject agent binding here.
