# Intake Guide

How a new medical document gets into Health Assist: upload it, let the text be read, get a
draft of the facts (from Hermes or by hand), review it against the original, and accept it.
Two entry points lead to the same result: the web app and the Telegram chat with Hermes. The
rules behind it: [reference/clinical.md](reference/clinical.md) §9; the design:
[spec/intake.md](spec/intake.md).

Nothing is filed into the record until a person accepts a draft **in the web app**. Hermes only
reads and drafts; a Telegram Accept is a choice that you confirm in the web app.

## 1. The process at a glance

```text
upload (web or Telegram)
  → the text is read on this server (OCR, about a minute)
  → draft: Hermes reads the page images and drafts (on request), or you write it yourself
  → review: compare each line with the original; correct the text read from the image if needed;
            answer open questions (ask for a revision) or correct the draft yourself
  → decide in the web app: Accept and file · Reject · Defer   (a Telegram Accept is confirmed here)
```

| Status in Clinical › Intake | Meaning | What you can do |
|---|---|---|
| reading text… | The worker is reading the text | Wait; the page refreshes by itself |
| text not readable | No usable text (a code says why) | Try again, upload a sharper scan, or discard |
| needs a draft | Text read, no draft yet | Ask the agent to draft, write it yourself, file as unverified, or discard |
| draft requested / agent drafting… | Waiting for Hermes / Hermes is working | Wait (or `/intake_drafting` in Telegram); withdraw the request |
| draft failed | Hermes could not draft it (a code says why) | Write it yourself, ask again, or discard |
| ready for review | A draft revision waits for your decision | Review, then accept, reject, defer, correct or ask for a revision |
| deferred | You deferred the latest revision | As above |
| Telegram choice to confirm (badge) | An Accept/Reject made in Telegram waits | Confirm it on the upload's page |

Accepted, rejected and discarded uploads leave the queue. An accepted document appears under
**Clinical › Documents**.

## 2. In the web app

### 2.1 Upload

Clinical › Intake › **Upload documents**: drop files or choose them (PDF, JPEG, PNG or
Markdown `.md`, at most 10 MiB each). The same file twice is recognized and not stored again.
Uploading needs the `user` or `admin` role; `reader` can only look.

### 2.2 Get a draft

Open the upload. Then either:

- **Ask the agent to draft…**: tick the consent box (the page images and text go to Hermes's
  configured model), optionally add a note ("only page 2 has results"). Hermes picks it up on
  its next scheduled run (every minute) or at once when you send `/intake_drafting` in
  Telegram. It first writes down what each page says (*Read from image*), then drafts the facts
  with quotes, and reports in Telegram.
- **Write it myself**: the form. Every line needs a quote copied exactly from the text read from
  the image or from the OCR text: select it in the left pane and press **Use selected text**. A
  badge shows whether the quote is found.
- **File as unverified…**: keep the text as a searchable document without extracted facts.
- **Discard upload…**: take it out of the process (wrong file, a better scan exists). Nothing is
  deleted; **Reopen** brings it back, and uploading the same file again reopens it too.

### 2.2a Lab history tables (e.g. an imported transcription)

A document with a table of results over time (tests as rows, dates as column headers) can be read
into lab values directly, without Hermes:

1. If the document was imported (Clinical › Documents), open it and press **Send to intake**: its
   original file is copied into Intake (the same file again opens the same upload).
2. On the upload page, **Draft from a table…**: enter the heading above the table (e.g. `Complete
   Combined Table`) and press **Preview**. It shows every test with its unit, reference and values
   per date, and what it could not read.
3. **Create draft**: one lab line per test and date, each quoting its table row. Empty cells and
   `--` are no measurement. A marker after a value, like `6.2 (+)`, is taken off the value
   (`6.2`) and noted on the line; the draft asks what it means. Text results (`negativ`) are kept as
   text.
4. Review and **Accept and file**, then assign the lab names once in **Clinical stats › Lab name
   assignments** (e.g. `Hba1C` in % → HbA1c). The values appear in Clinical stats; a value that is
   also in another report (same day and value) is shown once with both sources.

A draft holds up to 600 values (e.g. 56 tests × 9 dates = 504).

### 2.3 Review

Left pane: **Read from image** (what Hermes read, or what you wrote), **OCR text** (machine-read,
often wrong on forms) and **Original**. Right pane: the draft by kind — laboratory lines,
medications, pharmacy sale and items — each with its page and quote, and the **open questions**.

- If Hermes misread something on the page, **Correct the text** (left pane) and save: a new
  version. A draft quoting the earlier version can then not be accepted; correct the draft or ask
  for a revision.
- **Answer the open questions** with **Answer the questions / ask the agent to revise…**: one box
  per open question; answer the ones you can and leave the others empty, optionally add a note
  for anything else. Your answers are recorded as yours, not as document evidence. Hermes writes
  a new revision that applies each answer and removes the questions it settles; a question it
  keeps (e.g. your answer contradicts what is printed) stays with **You answered: …** under it,
  and the dialog shows your earlier answer next to it. Or **Correct it myself**: fix the values
  and delete the answered questions in the form.
- When a revision from the agent arrives, the page shows **Revision N from the agent is ready**
  with what changed (also when you come back later; the queue marks it **new revision**).
- **Revisions** (below the review) lists every revision: who wrote it, the request it answers
  (note and answers, each marked *resolved* or *still open*) and what changed against the one
  before — fields, lines added, removed or changed (old → new), questions resolved and new.
  **view** shows an earlier revision; only the latest can be accepted. The History (bottom of
  the page) lists every step with who did it.

### 2.4 Decide

- **Accept and file…**: files the document: its text (the draft, the text read from the image and
  the OCR) and its lines as written. If the draft still has open questions you must tick that you
  accept with them; they stay recorded. Lab results stay text: they do not become lab values.
- **Reject…**: the revision is not filed; write or request a new revision to continue.
- **Defer…**: keep it for later.

A decision always applies to exactly the revision on the screen; if something changed meanwhile
you get "reload and review again" instead.

## 3. In Telegram

Prerequisites (once, by the operator: §4): your Telegram user is in Hermes's allowlist and linked
to your Health Assist subject.

| You send | Hermes does |
|---|---|
| A file with the caption **`intake draft`** | Stores it for your subject, reads the text, and, because the caption asks for it, drafts it in the chat when the text is read (about a minute). It replies with the document id. |
| A file with the caption **`intake`** | Stores it and reads the text only; ask for a draft later in the web app (or send it again with `intake draft`). |
| A file without one of these captions | Not intake: Hermes treats it as a normal chat message. |
| Answers or corrections in plain words ("for the receipt: the date is the sale date") | Finds the document, asks for a revision with your words, and drafts it. |
| `/intake_review DOCUMENT_ID` | Shows the latest draft as a card: kind, title, each line with its quote, open questions, and **Accept** / **Reject** buttons. |
| **Accept** or **Reject** on the card | Records your choice for exactly that revision. **It is not final**: open the upload in the web app and press **Confirm accept…** (or reject). |
| `/intake_drafting` | Works through all pending draft requests now. |

The old consent caption `medical-intake consent-configured-model` still works and means `intake
draft`. Photos and PDFs up to 10 MiB. A card expires after 30 minutes; if the draft changed after
the card was shown, Accept is refused and you open the card again.

## 4. Operator setup

Once per installation (details: [deployment-local.md](deployment-local.md) §8):

```sh
# host, repository root: secrets, logins and services (also after updates that add them)
bash src/scripts/bootstrap.sh
# Hermes: register the medical and intake MCP servers and enable the Telegram plugin
docker compose stop hermes
docker compose run --rm hermes-register
docker compose up -d hermes
docker compose exec hermes hermes mcp test intake
# the scheduled drafting run (your own Telegram user id, not the bot's)
docker compose exec hermes hermes cron create "every 1m" "Work through pending intake draft requests." \
    --name intake-drafting --skill intake-drafting --monitor-script intake_pending.py \
    --deliver telegram:<your user id>
# link your Telegram user to a subject (who you act as in the audit: a Google account
# with user/admin rights for the subject, or local:admin)
docker compose run --rm tools access link-telegram <your user id> --subject default --as local:admin
docker compose run --rm tools access telegram-links
```

| Piece | Where |
|---|---|
| Your Telegram user id | `TELEGRAM_ALLOWED_USERS` in the Hermes home (`docker compose exec hermes grep TELEGRAM_ALLOWED_USERS /opt/data/.env`), or ask `@userinfobot` |
| Plugin | `agent/plugins/medical-intake/`, mounted read-only at `/opt/data/plugins/medical-intake`; enabled by `hermes-register` (`plugins.enabled`, `allow_gateway_injection`) and `HEALTH_INTAKE_ENABLED=1` in the Hermes home's `.env` |
| Skill | `agent/skills/intake-drafting/` (`/intake_drafting`) |
| Intake service | Compose service `intake` ([components/intake-service.md](components/intake-service.md)) |
| Model | Hermes's main model must accept images (or configure `auxiliary.vision` in Hermes) to read the page images |

Remove a link with `access unlink-telegram <user id>`; uploads and choices from that user are then
refused.

## 5. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Telegram: "Not stored: this Telegram user is not linked to Health Assist" | Link the id the reply names (your own user id, not the bot's: the bot's id is the number before the colon in its token): `access unlink-telegram <wrong id>`, then `access link-telegram <your id> …` (§4) |
| Telegram: no reply to a file with the caption | The plugin is not loaded: run `hermes-register`, restart Hermes; check `HEALTH_INTAKE_ENABLED=1` and `plugins.enabled` in the Hermes home; you must be in `TELEGRAM_ALLOWED_USERS` and in a private chat |
| A draft request stays "draft requested" | No scheduled run (§4) and no `/intake_drafting`; or the intake MCP server is not registered (`hermes mcp test intake`) |
| Hermes log: `monitor source failed … PermissionError` | An old `intake_pending.py`: update the repository and restart Hermes |
| Hermes log: "the bot can't send messages to the bot" | The cron job delivers to the bot's id: `hermes cron edit <job> --deliver telegram:<your user id>` |
| Hermes log: `skill_manage … Read-only file system` | Hermes's background review tried to edit a reviewed skill; harmless. `auxiliary.background_review.enabled: false` stops it |
| The draft reads only garbled OCR | The model cannot see images: use a vision-capable main model or `auxiliary.vision` |
| "the transcription was corrected after this revision" | You corrected the text read from the image: correct the draft or ask for a revision |
| The original PDF shows blank | Update: the viewer needs its image decoders (fixed in the current version) |
