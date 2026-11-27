"""The agent API result envelope, shared by REST routes and MCP tools (legacy semantics).

Success: ``{"data": <result>, "empty": <true when the result is empty>}``. Failures map
to a fixed error code; exception text never reaches the agent:

| Failure                                         | Status | ``error``                         |
|-------------------------------------------------|--------|-----------------------------------|
| invalid value (dates, limits, metric)           | 400    | ``invalid_request``               |
| database unreachable, statement error, no subject | 503  | ``data_unavailable``              |
| encoded result larger than 512 KiB              | 413    | ``response_too_large_reduce_limit`` |
| anything else                                   | 500    | ``internal_error``                |

Decimals are encoded as their exact text, dates and times as ISO 8601.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, time
from decimal import Decimal

import psycopg
from psycopg_pool import PoolTimeout

from ..db import DatabaseUnavailable
from .backend import SubjectUnavailable

MAX_RESPONSE_BYTES = 524288

log = logging.getLogger(__name__)


def serialize(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    raise TypeError("unsupported response type")


def error_code(exc: BaseException) -> tuple[int, str]:
    if isinstance(exc, (ValueError, TypeError)):
        return 400, "invalid_request"
    if isinstance(exc, (psycopg.Error, DatabaseUnavailable, PoolTimeout, SubjectUnavailable)):
        log.warning("agent read failed: %s", type(exc).__name__)
        return 503, "data_unavailable"
    log.error("agent read failed unexpectedly: %s", type(exc).__name__)
    return 500, "internal_error"


def envelope_or_error(*, result=None, exc: BaseException | None = None) -> tuple[int, dict]:
    """(HTTP status, JSON-ready payload) for a result or a failure."""
    if exc is not None:
        status, code = error_code(exc)
        return status, {"error": code}
    try:
        encoded = json.dumps({"data": result, "empty": not bool(result)}, default=serialize, allow_nan=False)
    except (TypeError, ValueError) as error:
        status, code = 500, "internal_error"
        log.error("agent result not serializable: %s", type(error).__name__)
        return status, {"error": code}
    if len(encoded.encode()) > MAX_RESPONSE_BYTES:
        return 413, {"error": "response_too_large_reduce_limit"}
    return 200, json.loads(encoded)
