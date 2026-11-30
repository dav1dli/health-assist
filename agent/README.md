# Hermes Agent Material

Policy, reviewed skills and helper scripts for the Hermes chat agent, the optional `agent`
profile of the Compose deployment. Everything here is generic and public: no patient data, no
operator identifiers, no provider endpoints or keys.

| Path | What it is |
|---|---|
| `instructions/AGENTS.md` | Evidence policy, mounted read-only as `/workspace/AGENTS.md` |
| `skills/medical-evidence/`, `skills/clinician-visit-preparation/` | Reviewed skills, mounted read-only |
| `register_medical_mcp.py` | One-off registration of the `medical` MCP server (`hermes-register`) |
| `check_skills.py` | Live check of the skill mounts inside `hermes` |
| `skills/intake-drafting/` | Reviewed skill: draft intake proposals from page images, mounted read-only |
| `register_intake.py` | Registration of the `intake` MCP server (`hermes-register` runs it after `register_medical_mcp.py`) |
| `scripts/intake_pending.py` | Monitor script of the scheduled intake-drafting run, mounted read-only into the Hermes home |
| `plugins/medical-intake/` | Telegram intake plugin (uploads, review cards, choices), mounted read-only and enabled by `register_intake.py` |

Documentation: [docs/components/hermes.md](../docs/components/hermes.md) (setup, Compose
services, tests) and [docs/components/agent-api.md](../docs/components/agent-api.md) (the tools).

Hermes image: `nousresearch/hermes-agent`, pinned by digest in `.env.example`
(upstream: https://github.com/NousResearch/hermes-agent).
