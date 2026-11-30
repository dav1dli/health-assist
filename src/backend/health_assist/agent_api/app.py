"""The agent API: token-authenticated, read-only REST and MCP for the Hermes agent.

A separate ASGI app (its own container later, reachable as ``medical-api:8000`` on the
agent network), connecting only as ``health_agent``. It keeps the legacy medical API
contract (clinical.md §7.2/§7.3) so the existing Hermes registration and skills work
unchanged:

| Method + path              | Body (defaults, bounds)                                         |
|----------------------------|-----------------------------------------------------------------|
| GET  /healthz              | none, no token: ``{"status": "alive"}``                         |
| POST /v1/ready             | ``{}``: role ``health_agent``, schema and bound subject present |
| POST /v1/coverage          | ``limit`` 100 (1-1000)                                          |
| POST /v1/history           | ``metric``, ``start``, ``end``, ``limit`` 100 (1-100), ``include_unverified`` |
| POST /v1/summary           | ``metric``, ``start``, ``end``                                  |
| POST /v1/documents         | ``query`` "" (<=2000), ``limit`` 20 (1-20)                      |
| POST /v1/document          | ``document_id``, ``offset`` 0 (<=1e6), ``limit`` 4000 (1-8000)  |
| POST /v1/assays/history    | ``metric?``, ``start``, ``end``, ``limit`` 20 (1-100)           |
| POST /v1/wellbeing/{coverage,history,summary} | as the clinical ones, no ``include_unverified`` |
| POST /mcp                  | MCP streamable HTTP (mcp_server.py)                             |

Boundary (every request except ``GET /healthz``), in order: per-client rate limit
(``HEALTH_AGENT_RATE_LIMIT`` per minute and client address, 429 ``rate_limit_exceeded``),
bearer token (constant-time compare, 401 ``unauthorized``), no ``Origin`` header (403
``browser_origins_not_enabled``); for every request: no query string (400
``query_parameters_not_supported``), POST only on the ``/v1`` paths (405), body <= 8 KiB
(413 ``request_too_large``), MCP ``tools/call`` with unknown arguments (JSON-RPC -32602).
Responses: ``{"data", "empty"}`` or ``{"error"}`` (serialize.py), schema errors 422
``invalid_request_schema``, ``Cache-Control: no-store``. No OpenAPI or docs endpoints.

Every read is bound to one subject: ``HEALTH_AGENT_SUBJECT`` or the default subject.
"""

from __future__ import annotations

import hmac
import json
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import __version__
from ..config import ConfigError, Settings, read_secret
from ..db import Database
from ..web.limits import RateLimiter
from .backend import AgentBackend
from .mcp_server import create_mcp_app, unknown_arguments
from .serialize import envelope_or_error

MAX_BODY_BYTES = 8192
POST_PATHS = frozenset({"/v1/ready", "/v1/coverage", "/v1/history", "/v1/summary", "/v1/wellbeing/coverage",
                        "/v1/wellbeing/history", "/v1/wellbeing/summary", "/v1/documents", "/v1/document",
                        "/v1/assays/history"})
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43,256}$")
_RESPONSE_HEADERS = ((b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"))


LEGACY_SECRET_KEY = "medical_api_token"


def read_agent_token(settings: Settings) -> str:
    """The bearer token from HEALTH_AGENT_TOKEN_FILE (URL-safe, 43-256 characters).

    The file holds either the token itself or the legacy secret document
    ``{"medical_api_token": "<token>"}`` (``private/secrets/medical_api_token.json``, which
    bundles carry and the Hermes registration reads), so the same secret can be mounted
    for both. Never part of an error message."""
    token = read_secret(settings.agent_token_file, "HEALTH_AGENT_TOKEN_FILE").strip()
    if token.startswith("{"):
        try:
            document = json.loads(token)
        except ValueError:
            document = None
        if not isinstance(document, dict) or set(document) != {LEGACY_SECRET_KEY} \
                or not isinstance(document[LEGACY_SECRET_KEY], str):
            raise ConfigError(f'HEALTH_AGENT_TOKEN_FILE: a JSON secret must be {{"{LEGACY_SECRET_KEY}": "<token>"}}')
        token = document[LEGACY_SECRET_KEY]
    if not TOKEN_PATTERN.match(token):
        raise ConfigError("HEALTH_AGENT_TOKEN_FILE must hold a URL-safe token of 43 to 256 characters")
    return token


class Boundary:
    """ASGI middleware enforcing the request rules listed in the module docstring."""

    def __init__(self, app, token: str, limiter: RateLimiter, max_body_bytes: int = MAX_BODY_BYTES,
                 post_paths: frozenset[str] = POST_PATHS, argument_check=unknown_arguments,
                 path_limits: dict[str, int] | None = None):
        self.app = app
        self.expected = ("Bearer " + token).encode()
        self.limiter = limiter
        self.max_body_bytes = max_body_bytes
        self.post_paths = post_paths
        self.argument_check = argument_check  # the intake service reuses this boundary
        self.path_limits = path_limits or {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def reject(status, error, extra=None):
            response = JSONResponse({"error": error}, status_code=status, headers=extra or {})
            await response(scope, receive, send_with_headers)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                names = {name for name, _ in _RESPONSE_HEADERS}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in names]
                message = {**message, "headers": headers + list(_RESPONSE_HEADERS)}
            await send(message)

        headers = scope.get("headers", [])
        if not (scope["path"] == "/healthz" and scope["method"] == "GET"):
            client = (scope.get("client") or ("unknown", 0))[0]
            if not self.limiter.allow(client):
                return await reject(429, "rate_limit_exceeded", {"Retry-After": "60"})
            authorization = [value for name, value in headers if name.lower() == b"authorization"]
            if len(authorization) != 1 or len(authorization[0]) > 1024 \
                    or not hmac.compare_digest(authorization[0], self.expected):
                return await reject(401, "unauthorized", {"WWW-Authenticate": "Bearer"})
            if any(name.lower() == b"origin" for name, _ in headers):
                return await reject(403, "browser_origins_not_enabled")
        if scope.get("query_string"):
            return await reject(400, "query_parameters_not_supported")
        if scope["path"] in self.post_paths and scope["method"] != "POST":
            return await reject(405, "method_not_allowed", {"Allow": "POST"})
        body = bytearray()
        limit = self.path_limits.get(scope["path"], self.max_body_bytes)
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                return await reject(413, "request_too_large")
            if not message.get("more_body", False):
                break
        if scope["path"] == "/mcp" and scope["method"] == "POST":
            unknown = self.argument_check(bytes(body))
            if unknown is not None:
                response = JSONResponse({"jsonrpc": "2.0", "id": unknown[0],
                                         "error": {"code": -32602, "message": "Unknown tool argument"}})
                return await response(scope, receive, send_with_headers)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, send_with_headers)


# ---- Request models (legacy bounds; strict types, unknown fields refused) ---------------------

class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CoverageRequest(_Request):
    limit: int = Field(default=100, ge=1, le=1000)


class MetricRequest(_Request):
    metric: str = Field(min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_.]*$")
    start: str | None = Field(default=None, max_length=10)
    end: str | None = Field(default=None, max_length=10)


class HistoryRequest(MetricRequest):
    limit: int = Field(default=100, ge=1, le=100)
    include_unverified: bool = False


class WellbeingHistoryRequest(MetricRequest):
    limit: int = Field(default=100, ge=1, le=100)


class AssayHistoryRequest(_Request):
    metric: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[a-z][a-z0-9_.]*$")
    start: str | None = Field(default=None, max_length=10)
    end: str | None = Field(default=None, max_length=10)
    limit: int = Field(default=20, ge=1, le=100)


class DocumentsRequest(_Request):
    query: str = Field(default="", max_length=2000)
    limit: int = Field(default=20, ge=1, le=20)


class DocumentRequest(_Request):
    document_id: int = Field(ge=1, le=9223372036854775807)
    offset: int = Field(default=0, ge=0, le=1000000)
    limit: int = Field(default=4000, ge=1, le=8000)


class EmptyRequest(_Request):
    pass


def _respond(operation) -> JSONResponse:
    try:
        result = operation()
    except Exception as exc:
        status, payload = envelope_or_error(exc=exc)
    else:
        status, payload = envelope_or_error(result=result)
    return JSONResponse(payload, status_code=status)


def _bounded(rows, limit):
    return {"items": rows[:limit], "total": len(rows), "truncated": len(rows) > limit}


def create_app(settings: Settings | None = None, *, database: Database | None = None, backend=None,
               token: str | None = None) -> FastAPI:
    """Build the agent API. Reads the token now (fails without a valid one); the database
    is first used by a request. ``backend`` and ``token`` exist for tests."""
    settings = settings or Settings.from_env()
    token = token if token is not None else read_agent_token(settings)
    database = database or Database(settings, application="agent")
    backend = backend or AgentBackend(database, settings.agent_subject)
    mcp_app = create_mcp_app(backend, settings.agent_allowed_hosts)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield
        database.close()

    app = FastAPI(title="Health Assist agent API", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.backend = backend
    app.add_middleware(Boundary, token=token, limiter=RateLimiter(settings.agent_rate_limit))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse({"error": "invalid_request_schema"}, status_code=422)

    @app.get("/healthz")
    def healthz():
        return {"status": "alive"}

    @app.post("/v1/ready")
    def ready(body: EmptyRequest | None = None):
        return _respond(backend.ready)

    @app.post("/v1/coverage")
    def coverage(body: CoverageRequest):
        return _respond(lambda: _bounded(backend.coverage(), body.limit))

    @app.post("/v1/history")
    def history(body: HistoryRequest):
        return _respond(lambda: backend.history(body.metric, body.start, body.end, body.limit,
                                                body.include_unverified))

    @app.post("/v1/summary")
    def summary(body: MetricRequest):
        return _respond(lambda: backend.summary(body.metric, body.start, body.end))

    @app.post("/v1/wellbeing/coverage")
    def wellbeing_coverage(body: CoverageRequest):
        return _respond(lambda: _bounded(backend.wellbeing_coverage(), body.limit))

    @app.post("/v1/wellbeing/history")
    def wellbeing_history(body: WellbeingHistoryRequest):
        return _respond(lambda: backend.wellbeing_history(body.metric, body.start, body.end, body.limit))

    @app.post("/v1/wellbeing/summary")
    def wellbeing_summary(body: MetricRequest):
        return _respond(lambda: backend.wellbeing_summary(body.metric, body.start, body.end))

    @app.post("/v1/documents")
    def documents(body: DocumentsRequest):
        return _respond(lambda: backend.documents(body.query, body.limit))

    @app.post("/v1/document")
    def document(body: DocumentRequest):
        return _respond(lambda: backend.read_document(body.document_id, body.offset, body.limit))

    @app.post("/v1/assays/history")
    def assay_history(body: AssayHistoryRequest):
        return _respond(lambda: backend.assay_history(body.metric, body.start, body.end, body.limit))

    app.mount("/", mcp_app)
    return app
