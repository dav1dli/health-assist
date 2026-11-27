# Hermes Agent Material

Policy, skills and helpers for the Hermes chat agent (Telegram), the optional `agent`
profile of the Compose deployment. Setup and operation: [docs/deployment-local.md](../docs/deployment-local.md)
§ "Hermes agent". Everything here is generic and public: no patient data, no operator
identifiers, no provider endpoints or keys. Those live only in the Hermes home volume.

| Path | Used by | What it is |
|---|---|---|
| `instructions/AGENTS.md` | `hermes` (read-only at `/workspace/AGENTS.md`) | Evidence policy: bounded read-only tools, clinical vs wellbeing separation, no diagnosis, cite sources |
| `skills/medical-evidence/` | `hermes` (read-only at `/opt/data/skills/medical-evidence`) | Reviewed skill: answer a record question from the MCP tools |
| `skills/clinician-visit-preparation/` | `hermes` (read-only) | Reviewed skill and briefing template for appointment preparation |
| `register_medical_mcp.py` | `hermes-register` (one-off) | Adds the `medical` MCP server (`http://agent-api:8000/mcp`, nine read-only tools) to the Hermes configuration; the token goes only into the home's private `.env` |
| `check_skills.py` | run inside `hermes` | Checks that the reviewed skills are enabled and mounted read-only while the skills parent stays writable |
| `skills/document-intake/`, `plugins/medical-intake/`, `register_intake.py` | nothing (inactive) | Legacy chat intake, kept for reference only |

## Intake is not registered

The intake plugin, its skill and `register_intake.py` stay in the tree but are **not mounted
and not registered**: they talk to the legacy draft-only intake service (`intake-api`),
which Health Assist does not run. Intake is being rebuilt web-first ([backlog](../docs/backlog.md),
"Intake rework"); the new flow will replace this material. A static test
(`tests/agent/test_agent_material.py`) fails if Compose mounts or registers it.

## Agent API and token

The `hermes` service reaches only `agent-api:8000` on the internal `agent` network (plus the
`model_egress` network for the LLM provider and Telegram). The agent API is read-only, runs as
the `health_agent` database login and answers for one subject (`HEALTH_AGENT_SUBJECT`, default
the default subject). Its bearer token is `private/secrets/medical_api_token`, mounted as the
Compose secret `medical_api_token`; a token restored from a legacy bundle
(`medical_api_token.json`) is unwrapped by `secrets init`, and `register_medical_mcp.py`
accepts both forms.

## Tests

- `bash tests/agent/run_agent_tests.sh` — skill front matter and safety contract, policy text,
  registration (configuration preserved, token never in `config.yaml`, legacy JSON token),
  tool list equal to the agent API's MCP tools, Compose mounts, no operator-specific content.
- Live check after setup: `docker compose exec hermes python3 /opt/health-assist/check_skills.py`.

Hermes image: `nousresearch/hermes-agent:v0.22.2`, pinned by digest in `.env.example`
(upstream: https://github.com/NousResearch/hermes-agent).
