"""The intake service ASGI app (see the package docstring)."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import __version__
from ..agent_api.app import TOKEN_PATTERN, Boundary
from ..agent_api.serialize import envelope_or_error
from ..config import ConfigError, Settings, read_secret
from ..db import Database
from ..intake import IntakeError, agent, chat
from ..web.limits import RateLimiter
from .mcp_server import MAX_BODY_BYTES, create_mcp_app, unknown_arguments

ACTOR = "agent:hermes"
POST_PATHS = frozenset({"/v1/pending", "/v1/chat/upload", "/v1/chat/review-card", "/v1/chat/review-intent"})
UPLOAD_PATH = "/v1/chat/upload"
UPLOAD_BODY_MAX = 15 * 1024 * 1024  # a 10 MiB file, base64-encoded, plus the JSON around it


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

    # ---- Chat dialog (MCP) and the Telegram plugin (REST) ----
    def recent(self, limit: int) -> list[dict]:
        return self._run(lambda conn: chat.recent(conn, limit))

    def request_revision(self, document_id: uuid.UUID, note: str) -> dict:
        return self._run(lambda conn: chat.request_revision(conn, document_id, note, self.actor))

    def chat_upload(self, chat_user_id: str, filename: str, data: bytes, consent: bool) -> dict:
        return self._run(lambda conn: chat.upload(conn, chat_user_id, filename, data, consent))

    def review_card(self, chat_user_id: str, document_id: uuid.UUID) -> dict:
        return self._run(lambda conn: chat.review_card(conn, chat_user_id, document_id))

    def review_intent(self, chat_user_id: str, card_id: uuid.UUID, choice: str) -> dict:
        return self._run(lambda conn: chat.review_intent(conn, chat_user_id, card_id, choice))


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


ChatUser = Annotated[str, Field(pattern=r"^[0-9]{1,20}$")]
UUIDText = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")]


class ChatUploadRequest(EmptyRequest):
    telegram_user_id: ChatUser
    filename: Annotated[str, Field(min_length=1, max_length=255)]
    content_base64: Annotated[str, Field(min_length=4, max_length=UPLOAD_BODY_MAX)]
    consent: bool = False


class ReviewCardRequest(EmptyRequest):
    telegram_user_id: ChatUser
    document_id: UUIDText


class ReviewIntentRequest(EmptyRequest):
    telegram_user_id: ChatUser
    card_id: UUIDText
    choice: Literal["accept", "reject"]


def _answer(operation) -> JSONResponse:
    """``{"data"}`` on success; ``{"error", "message"}`` (409/400) for a refusal the plugin can
    show; fixed codes otherwise. Messages never contain document content."""
    try:
        result = operation()
    except IntakeError as exc:
        status = 400 if exc.code in ("invalid_upload", "invalid_proposal") else 404 if exc.code == "document_not_found" else 409
        return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=status)
    except Exception as exc:  # noqa: BLE001 - mapped to a fixed code
        status, payload = envelope_or_error(exc=exc)
        return JSONResponse(payload, status_code=status)
    status, payload = envelope_or_error(result=result)
    return JSONResponse(json.loads(json.dumps(payload)), status_code=status)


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
                       max_body_bytes=MAX_BODY_BYTES, post_paths=POST_PATHS, argument_check=unknown_arguments,
                       path_limits={UPLOAD_PATH: UPLOAD_BODY_MAX})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse({"error": "invalid_request_schema"}, status_code=422)

    @app.get("/healthz")
    def healthz():
        return {"status": "alive"}

    @app.post("/v1/pending")
    def pending(body: EmptyRequest | None = None):
        """Open request and document ids only (no content): the scheduled check prints the
        request ids; the Telegram plugin waits for its upload's request."""
        try:
            items = [{"id": item["id"], "document_id": item["document_id"], "created_at": item["created_at"]}
                     for item in service.pending()]
        except Exception as exc:  # noqa: BLE001 - mapped to a fixed code
            status, payload = envelope_or_error(exc=exc)
            return JSONResponse(payload, status_code=status)
        status, payload = envelope_or_error(result={"items": items})
        return JSONResponse(json.loads(json.dumps(payload)), status_code=status)

    @app.post("/v1/chat/upload")
    def chat_upload(body: ChatUploadRequest):
        """A Telegram upload of a linked user (the plugin); ``consent`` = the consent caption."""
        try:
            data = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError):
            return JSONResponse({"error": "invalid_upload", "message": "content_base64 is not base64"}, status_code=400)
        return _answer(lambda: service.chat_upload(body.telegram_user_id, body.filename, data, body.consent))

    @app.post("/v1/chat/review-card")
    def review_card(body: ReviewCardRequest):
        """The latest revision of the user's upload as a review card (valid 30 minutes)."""
        return _answer(lambda: service.review_card(body.telegram_user_id, uuid.UUID(body.document_id)))

    @app.post("/v1/chat/review-intent")
    def review_intent(body: ReviewIntentRequest):
        """Accept or Reject on a card: a choice, confirmed by a person in the web app."""
        return _answer(lambda: service.review_intent(body.telegram_user_id, uuid.UUID(body.card_id), body.choice))

    app.mount("/", mcp_app)
    return app
