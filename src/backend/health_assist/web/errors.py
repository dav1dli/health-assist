"""One error envelope for every API error: ``{"error": code, "message": safe_text}``.

``code`` is a stable machine-readable string; ``message`` is a short fixed text written
here, never ``str(exception)``, so database details, SQL or row values never reach a
client. Unexpected exceptions are logged by type only (with a traceback at DEBUG level).
"""

from __future__ import annotations

import logging

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..db import QUERY_CANCELED, SCHEMA_MISSING_SQLSTATES, DatabaseUnavailable, is_unavailable_error

log = logging.getLogger(__name__)


class ApiError(Exception):
    """Raise from routes and dependencies to answer with the envelope."""

    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None,
                 extra: dict | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.extra = extra or {}  # additional, safe envelope fields (e.g. the current revision on a conflict)


def envelope(status: int, code: str, message: str, headers: dict[str, str] | None = None,
             extra: dict | None = None) -> JSONResponse:
    """The error response. API errors are never cached. ``extra`` adds fields after
    ``error`` and ``message`` (never overriding them)."""
    body = {"error": code, "message": message}
    body.update({key: value for key, value in (extra or {}).items() if key not in body})
    return JSONResponse(body, status_code=status,
                        headers={"Cache-Control": "no-store", **(headers or {})})


# Common errors, so routes and middleware use the same codes and texts.
def database_unavailable() -> ApiError:
    return ApiError(503, "database_unavailable", "The database is unavailable. Try again later.")


def schema_not_initialized() -> ApiError:
    return ApiError(409, "schema_not_initialized", "The database schema has not been initialized.")


_HTTP_CODES = {
    400: ("bad_request", "The request is malformed."),
    401: ("unauthenticated", "Sign-in is required."),
    403: ("forbidden", "You do not have access to this resource."),
    404: ("not_found", "Not found."),
    405: ("method_not_allowed", "Method not allowed."),
    406: ("not_acceptable", "Not acceptable."),
    413: ("request_too_large", "The request body is too large."),
    415: ("json_required", "The request body must be JSON."),
    429: ("rate_limited", "Too many requests. Try again later."),
}


def error_for_exception(exc: BaseException) -> ApiError:
    """Map any exception to an ApiError without exposing its text."""
    if isinstance(exc, ApiError):
        return exc
    if is_unavailable_error(exc):
        return database_unavailable()
    if isinstance(exc, psycopg.Error) and getattr(exc, "sqlstate", None) in SCHEMA_MISSING_SQLSTATES:
        return schema_not_initialized()
    if getattr(exc, "sqlstate", None) == QUERY_CANCELED:
        log.error("statement timeout")
        return ApiError(503, "query_timeout", "The request took too long. Try again or choose a shorter period.")
    if log.isEnabledFor(logging.DEBUG):
        log.debug("unhandled exception", exc_info=exc)
    log.error("unhandled %s", type(exc).__name__)
    return ApiError(500, "internal_error", "An internal error occurred.")


def install(app: FastAPI) -> None:
    """Register the handlers that turn every exception into the envelope."""

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError):
        return envelope(exc.status, exc.code, exc.message, exc.headers, exc.extra)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        code, message = _HTTP_CODES.get(exc.status_code, ("http_error", "The request failed."))
        return envelope(exc.status_code, code, message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        # Name the offending fields (e.g. "query.subject") but never echo their values.
        fields = sorted({".".join(str(part) for part in error.get("loc", ())) for error in exc.errors()})
        message = "Invalid request parameters" + (f": {', '.join(fields)}." if fields else ".")
        return envelope(422, "invalid_request", message[:500])

    async def _mapped(request: Request, exc: Exception):
        error = error_for_exception(exc)
        return envelope(error.status, error.code, error.message, error.headers, error.extra)

    # Database errors are handled inside the app (so they are never re-raised to the
    # server); any other exception is caught by BoundaryMiddleware, and the Exception
    # handler below is the last resort for anything that slips past it.
    for exception_class in (psycopg.Error, DatabaseUnavailable, PoolTimeout, Exception):
        app.add_exception_handler(exception_class, _mapped)
