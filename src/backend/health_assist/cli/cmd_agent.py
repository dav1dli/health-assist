"""``agent`` group: run and smoke-test the agent API (health_assist/agent_api)."""

from __future__ import annotations

from .registry import CliError, Command, no_arguments


def _serve(args, settings) -> int:
    import uvicorn

    from ..agent_api import create_app

    app = create_app(settings)  # fails here (before binding) without a valid token
    uvicorn.run(app, host=settings.agent_bind_host, port=settings.agent_bind_port, workers=1,
                proxy_headers=False, server_header=False, access_log=False, log_config=None,
                log_level=settings.log_level.lower())
    return 0


def _smoke(args, settings) -> int:
    from ..agent_api.app import read_agent_token
    from ..agent_api.smoke import run_smoke

    if not run_smoke(settings.agent_url, read_agent_token(settings)):
        raise CliError("agent API smoke test failed (see the FAIL lines)")
    return 0


COMMANDS = (
    Command(
        group="agent", name="serve",
        summary="Run the agent API for Hermes (token-authenticated REST and MCP, read-only).",
        description="Listens on HEALTH_AGENT_BIND_HOST:HEALTH_AGENT_BIND_PORT and serves the legacy medical API "
                    "contract: POST /v1/* REST routes and the MCP endpoint /mcp "
                    "with the nine read-only tools (medical_*, wellbeing_*) the Hermes registration uses. Every "
                    "request except GET /healthz needs the bearer token from HEALTH_AGENT_TOKEN_FILE; requests "
                    "are rate limited per client address. All reads are bound to HEALTH_AGENT_SUBJECT (default: "
                    "the default subject) and run as health_agent (read-only). One worker, no proxy headers, no "
                    "access log. It starts even when the database is down (reads then answer 503 "
                    "data_unavailable).",
        login="health_agent", changes_data=False,
        examples=("health-assist agent serve",
                  "HEALTH_AGENT_BIND_HOST=0.0.0.0 HEALTH_AGENT_SUBJECT=alex health-assist agent serve"),
        arguments=no_arguments, run=_serve,
    ),
    Command(
        group="agent", name="smoke",
        summary="Call every agent API endpoint and MCP tool once and report status and shape only.",
        description="Runs against HEALTH_AGENT_URL with the token from HEALTH_AGENT_TOKEN_FILE: every REST route "
                    "and every MCP tool with synthetic parameters (non-existent metric names, an empty document "
                    "query, limit 1), plus the refusals (missing or wrong token, wrong method, query string, "
                    "invalid metric, over-limit, unknown MCP argument). Prints one line per check with the HTTP "
                    "status and the shape of the answer (keys, types, list lengths), never values or the token, "
                    "and exits 1 when a check fails. It needs no database login itself.",
        login="none", changes_data=False,
        examples=("health-assist agent smoke", "HEALTH_AGENT_URL=http://127.0.0.1:8000 health-assist agent smoke"),
        arguments=no_arguments, run=_smoke,
    ),
)
