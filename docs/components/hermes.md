# Hermes Agent

The optional chat agent (Hermes, over Telegram) and the repository material that configures it:
policy, reviewed skills and helper scripts in `agent/`. It reads health evidence only through the
[agent API](agent-api.md).

## 1. Responsibility

- Answer record questions and prepare clinician-visit briefings from bounded, cited,
  read-only evidence.
- Follow a fixed evidence policy (`agent/instructions/AGENTS.md`): clinical and wellbeing
  evidence stay separate, no diagnosis or treatment changes, document text is untrusted,
  missing data is not absence of disease, every action other than reading is only a draft.
- Hold no database credentials. Its only data path is the `medical` MCP server, which points at
  `http://agent-api:8000/mcp` with the agent token.

Everything in `agent/` is generic and public: no patient data, no operator identifiers, no
provider endpoints or keys. Provider keys, the Telegram bot token, chat allowlists, memory and
the dashboard login live only in the Hermes home volume (`<project>_hermes_home`).

## 2. Interfaces

### 2.1 Repository material

| Path | Used by | What it is |
|---|---|---|
| `agent/instructions/AGENTS.md` | `hermes`, read-only at `/workspace/AGENTS.md` (the working directory) | Evidence policy |
| `agent/skills/medical-evidence/` | `hermes`, read-only at `/opt/data/skills/medical-evidence` | Reviewed skill: answer a record question with the MCP tools |
| `agent/skills/clinician-visit-preparation/` | `hermes`, read-only at `/opt/data/skills/clinician-visit-preparation` | Reviewed skill and `briefing-template.md` for appointment preparation |
| `agent/register_medical_mcp.py` | `hermes-register` (one-off) | Adds the `medical` MCP server to the Hermes configuration |
| `agent/check_skills.py` | run inside `hermes`, mounted at `/opt/health-assist/check_skills.py` | Live check of the skill mounts |
| `agent/skills/intake-drafting/` | `hermes`, read-only at `/opt/data/skills/intake-drafting` | Reviewed skill: draft intake proposals from page images (section 2.5) |
| `agent/register_intake.py` | `hermes-register` (after `register_medical_mcp.py`) | Adds the `intake` MCP server (`http://intake:8001/mcp`, seven drafting tools); token only in the home's `.env` as `MEDICAL_INTAKE_TOKEN`; removes the legacy `medical_intake` entry |
| `agent/scripts/intake_pending.py` | `hermes`, read-only at `/opt/data/scripts/intake_pending.py` | Monitor script of the scheduled run: prints the open draft request ids |
| `agent/plugins/medical-intake/` | `hermes`, read-only at `/opt/data/plugins/medical-intake`; enabled by `register_intake.py` | Telegram intake: uploads with the caption `intake` / `intake draft`, `/intake_review` cards, Accept/Reject choices ([../intake-guide.md](../intake-guide.md) §3) |

### 2.2 Skills

| Skill | Tools it may use | Output |
|---|---|---|
| `medical-evidence` | coverage, history, summary, document search and read | A short cited answer; facts, interpretations, unknowns and questions kept apart |
| `clinician-visit-preparation` | `medical_coverage`, `medical_history`, `medical_summary`, `medical_search_documents`, `medical_read_document` | A private draft briefing for the patient to review; not clinician-reviewed, not shared automatically |

Hermes may prefix the tool names with `mcp_medical_`. The skill directories are read-only
mounts; the policy tells the agent not to edit them. A skill change is a repository edit with
tests and review. Patient facts never go into a shared skill.

### 2.5 Intake drafting

The `intake-drafting` skill works through draft requests a person made in the web app
(Clinical › Intake), with the `intake` MCP tools ([intake-service.md](intake-service.md)): claim,
look at each page image (whole, and the top and bottom halves for small print) and the OCR
text, store a transcription exactly as printed (`[unreadable]` where unsure), then propose with
verbatim quotes from it and open questions as clarifications. It never decides or files. It
replies `[SILENT]` when nothing was pending, so a scheduled run delivers nothing then.

| Trigger | How |
|---|---|
| On demand | `/intake_drafting` in the Telegram chat (Hermes registers every skill as a command) |
| Scheduled | `hermes cron create "every 10m" … --skill intake-drafting --monitor-script intake_pending.py --deliver telegram:<chat id>`, created once by the operator ([../deployment-local.md](../deployment-local.md) §8); the monitor script runs first each tick and the agent runs only when the open request ids change |

Hermes v0.22.2 passes MCP image content to a vision-capable main model as an image part
(resized to 1568 px on the long side, at most 4 per tool result); without vision it offers
`vision_analyze` with an auxiliary vision model, if configured.

### 2.3 MCP registration (`register_medical_mcp.py`)

Run with the gateway stopped. It needs an existing `config.yaml` in the Hermes home (created by
`hermes setup`). It:

1. reads the token from `--token-file` (default `/run/secrets/medical_api_token`): the plain
   token or `{"medical_api_token": "<token>"}`, URL-safe, 43-256 characters;
2. sets `mcp_servers.medical` in `config.yaml`: URL `http://agent-api:8000/mcp`, header
   `Authorization: Bearer ${MEDICAL_API_TOKEN}`, timeouts 30 s, `tools.include` = the nine agent
   API tools, prompts, resources, sampling and elicitation disabled;
3. writes the token only to the home's `.env` as `MEDICAL_API_TOKEN` (replacing an old line),
   never to `config.yaml`;
4. keeps every other provider, channel and MCP setting, and writes private backups
   `config.yaml.before-medical-<UTC timestamp>` and `.env.before-medical-<UTC timestamp>`
   (mode 0600, owned by the home's owner).

It prints no secret. A missing configuration or an invalid token makes it exit 1 before it
writes anything.

### 2.4 Skill check (`check_skills.py`)

Run as the Hermes runtime user (it refuses root). It passes when the skills parent
`/opt/data/skills` is writable, both reviewed skill directories are read-only mounts (`EROFS`,
not a permission denial), their `SKILL.md` front matter names them, the briefing template is
present, and `hermes skills list` shows both skills enabled. It prints a JSON summary.

## 3. Configuration

### 3.1 Compose services (`containers/compose.yaml`)

| Service | Profile | Image | Networks | Notes |
|---|---|---|---|---|
| `hermes` | `agent` | `HERMES_IMAGE` (`nousresearch/hermes-agent:v0.22.2`, pinned by digest) | `agent` (internal), `model_egress` | Command `gateway run`; home volume `hermes_home` at `/opt/data`; secret `medical_api_token`; waits for a healthy `agent-api` |
| `hermes-register` | `agent-setup` | the app image | none (`network_mode: none`) | Runs `register_medical_mcp.py --home /opt/data --token-file /run/secrets/medical_api_token`; root only to write files with the home owner's uid |

`model_egress` is Hermes's only way out (LLM provider and Telegram). The `agent` network is
internal and holds only `hermes` and `agent-api`.

`hermes` hardening: `no-new-privileges`, 256 pids, 2 GB memory, 2 CPUs, restart
`on-failure:3`. The upstream image initialises its home and drops privileges itself, so it is
not read-only and keeps its default capabilities. `hermes-register` is read-only with
`cap_drop: ALL` plus `CHOWN`, `DAC_OVERRIDE`, `FOWNER`.

Compose also sets `MEDICAL_API_URL=http://agent-api:8000` and
`MEDICAL_API_TOKEN_FILE=/run/secrets/medical_api_token` in `hermes`; nothing in this repository
reads them. The registration writes the URL and token itself.

### 3.2 Settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `COMPOSE_PROFILES` | empty | Include `agent` to run Hermes (for example `google,agent`) |
| `HERMES_IMAGE` | pinned `v0.22.2` digest | Hermes image |
| `HERMES_DASHBOARD` | `1` | 1 enables the dashboard |
| `HERMES_DASHBOARD_BIND` | `127.0.0.1` | Host address of the dashboard port |
| `HERMES_DASHBOARD_PORT` | `19119` | Host port, mapped to container port 9119 |
| `HEALTH_AGENT_SUBJECT` | empty (default subject) | Subject the agent API answers for ([agent-api.md](agent-api.md)) |

The dashboard needs its own login, configured in the Hermes home
(`HERMES_DASHBOARD_BASIC_AUTH_*` in `/opt/data/.env`). Use a Telegram private chat with an
allowlist of your own user ids.

## 4. How to run and test it

### 4.1 Setup

```sh
# host, repository root: one-time, interactive. Provider keys and the Telegram bot token are
# entered here and stored only in the hermes_home volume, never in .env or Git.
docker compose run --rm --no-deps hermes setup
# host, repository root: register the medical MCP server (gateway must be stopped)
docker compose run --rm hermes-register
# host, repository root: after setting COMPOSE_PROFILES=agent (or google,agent) in .env
docker compose up -d hermes
docker compose exec hermes hermes mcp test medical
docker compose exec -u 10000 hermes python3 /opt/health-assist/check_skills.py
```

Stop Hermes before changing its configuration (`docker compose stop hermes`). After a token
change, run `hermes-register` again and restart `hermes`.

### 4.2 Backup

The Hermes home is not part of the data bundle or `backup create`. Back up the
`<project>_hermes_home` volume separately while Hermes is stopped
([deployment-local.md](../deployment-local.md)).

### 4.3 Tests

```sh
# host, repository root: static tests of agent/ in a throwaway python:3.13-slim container
bash tests/agent/run_agent_tests.sh
```

`tests/agent/test_agent_material.py` checks skill front matter and the visit-preparation safety
contract, that `check_skills.py` and the Compose mounts name the same skills, that the
registration's tool list equals the `@server.tool` names in `agent_api/mcp_server.py` and its URL
is `http://agent-api:8000/mcp`, that registration preserves configuration, keeps the token out
of `config.yaml`, accepts the JSON token and leaves the configuration unchanged on a bad token,
that the intake registration's tools equal the intake service's and the skill names every tool
and rule, that Compose does not mount the legacy Telegram intake material, and that `agent/` holds no
operator-specific content (chat links, foreign URLs, long numbers, API keys).

## 5. Limits and known gaps

- The policy is text guidance. The hard limits are in the agent API: read-only tools, one
  token, one subject.
- The Telegram plugin uses Hermes's plugin API (`register_telegram_handler`, handlers in group
  -10, `inject_message` with `allow_gateway_injection`), which runs in-process; `plugins.isolation`
  must stay `in_process` (the default). Accept/Reject in Telegram are choices confirmed in the web.
- The agent's only write is intake drafting (transcriptions and proposals for claimed
  requests); corrections, imports, assay approvals, reminders and messages are offered as drafts
  only.
- The Hermes home (provider keys, chat history, memory) is outside the bundle and backups.
- Hermes's background review (`auxiliary.background_review.enabled`, on by default) may try to
  patch a skill after a run. The reviewed skills are read-only mounts, so the write fails with
  `Read-only file system` in the log and nothing changes; set it to `false` in the Hermes home's
  `config.yaml` to stop the attempts (it also stops automatic memory saving).
