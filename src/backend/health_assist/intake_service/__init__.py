"""The intake service for the Hermes agent: drafting only (docs/spec/intake.md §6).

A separate ASGI app (Compose service ``intake`` on the agent network, ``intake:8001``),
connecting only as ``health_intake_agent``, with its own bearer token
(``HEALTH_INTAKE_TOKEN_FILE``). The agent API stays read-only; this service is the agent's
only write path, and it can only claim draft requests and write transcriptions and
proposals for its claims. It cannot decide, accept, file or upload.

| Method + path | Purpose |
|---|---|
| GET  /healthz | no token: ``{"status": "alive"}`` |
| POST /v1/pending | ``{}`` → ``{"data": {"items": [{id, created_at}]}}``: open request ids (for the scheduled check) |
| POST /mcp | MCP streamable HTTP: the intake tools (mcp_server.py) |

Boundary: the agent API's (rate limit per client, bearer token in constant time, no
``Origin``, no query string, POST only on /v1, body ≤ 600 KiB, unknown MCP arguments
refused).
"""

from .app import create_app  # noqa: F401
