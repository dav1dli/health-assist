"""The intake service ASGI app (see the package docstring)."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from .. import __version__
from ..agent_api.app import TOKEN_PATTERN, Boundary
from ..agent_api.serialize import envelope_or_error
from ..config import ConfigError, Settings, read_secret
from ..db import Database
from ..intake import agent
from ..web.limits import RateLimiter
from .mcp_server import MAX_BODY_BYTES, create_mcp_app, unknown_arguments

ACTOR = "agent:hermes"
POST_PATHS = frozenset({"/v1/pending"})


def read_intake_token(settings: Settings) -> str:
    """The bearer token from HEALTH_INTAKE_TOKEN_FILE (URL-safe, 43-256 characters)."""
    token = read_secret(settings.intake_token_file, "HEALTH_INTAKE_TOKEN_FILE").strip()
    if not TOKEN_PATTERN.match(token):
        raise ConfigError("HEALTH_INTAKE_TOKEN_FILE must hold a URL-safe token of 43 to 256 characters")
    return token


class Service:
    """One intake operation per call, each on its own ``health_intake_agent`` connection
    (committed on success)."""

    def __init__(self, database: Database, actor: str = ACTOR):
        self.database = database
        self.actor = actor

    def _run(self, action):
        with self.database.connection("intake_agent") as conn:
            return action(conn)

    def pending(self, limit: int = agent.PENDING_MAX) -> list[dict]:
        return self._run(lambda conn: agent.pending(conn, limit))

    def claim(self, request_id: uuid.UUID | None) -> dict | None:
        return self._run(lambda conn: agent.claim(conn, request_id, self.actor))

    def read_page(self, request_id: uuid.UUID, page: int) -> dict:
        return self._run(lambda conn: agent.read_page(conn, request_id, page, self.actor))

    def page_image(self, request_id: uuid.UUID, page: int, part: str) -> bytes:
        return self._run(lambda conn: agent.page_image(conn, request_id, page, part, self.actor))

    def transcribe(self, request_id: uuid.UUID, pages: list[str], model: str) -> dict:
        return self._run(lambda conn: agent.transcribe(conn, request_id, pages, model, self.actor))

    def propose(self, request_id: uuid.UUID, expected_revision: int | None, proposal: dict) -> dict:
        return self._run(lambda conn: agent.propose(conn, request_id, expected_revision, proposal, self.actor))

    def fail(self, request_id: uuid.UUID, code: str) -> dict:
        return self._run(lambda conn: agent.fail(conn, request_id, code, self.actor))


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def create_app(settings: Settings | None = None, *, database: Database | None = None, service=None,
               token: str | None = None) -> FastAPI:
    """Build the intake service. Reads the token now (fails without a valid one); the
    database is first used by a request. ``service`` and ``token`` exist for tests."""
    settings = settings or Settings.from_env()
    token = token if token is not None else read_intake_token(settings)
    database = database or Database(settings, application="intake")
    service = service or Service(database)
    mcp_app = create_mcp_app(service, settings.intake_allowed_hosts)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with mcp_app.router.lifespan_context(mcp_app):
            yield
        database.close()

    app = FastAPI(title="Health Assist intake service", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.add_middleware(Boundary, token=token, limiter=RateLimiter(settings.intake_rate_limit),
                       max_body_bytes=MAX_BODY_BYTES, post_paths=POST_PATHS, argument_check=unknown_arguments)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse({"error": "invalid_request_schema"}, status_code=422)

    @app.get("/healthz")
    def healthz():
        return {"status": "alive"}

    @app.post("/v1/pending")
    def pending(body: EmptyRequest | None = None):
        """Open request ids only (no content): the scheduled check prints these."""
        try:
            items = [{"id": item["id"], "created_at": item["created_at"]} for item in service.pending()]
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed code
            status, payload = envelope_or_error(exc=exc)
            return JSONResponse(payload, status_code=status)
        status, payload = envelope_or_error(result={"items": items})
        return JSONResponse(json.loads(json.dumps(payload)), status_code=status)

    app.mount("/", mcp_app)
    return app
