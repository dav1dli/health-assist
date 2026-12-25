"""The device ingest service: a small ASGI app for PulsHealth uploads (``device-sync serve``).

| Method | Path              | Auth   | Answer                                                           |
|--------|-------------------|--------|------------------------------------------------------------------|
| GET    | /healthz          | none   | ``{"ok": true}``                                                 |
| GET    | /v1/capabilities  | bearer | protocol versions and features (the app's Test connection)      |
| POST   | /v1/batches       | bearer | 200 when stored (or already stored); 4xx refusals; 503 transient |

The bearer token and ``X-User-ID`` are checked in the database (``device_sync.authenticate`` /
``store_batch`` as ``health_device_ingest``, by the token's SHA-256): unknown or revoked token
401, another connection's user id 403. Every request body is read in full (up to the limit) so
a refusal leaves the connection usable. A batch is committed before the 200, as the app treats
any 2xx as stored for good; a header-only batch (the connection probe) is answered and not
stored. Workout GPS routes are discarded before storing. Logs name the connection id, reason,
wake trigger and line counts, never values.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import re

from .. import __version__
from ..config import Settings
from ..db import Database, is_unavailable_error
from . import protocol
from .admin import token_sha256
from .protocol import Refused

log = logging.getLogger("health_assist.device_ingest")

TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{20,256}$")
CAPABILITIES = {"protocolVersions": [1], "features": ["batches"], "server": "health-assist", "version": __version__}
UNAUTHORIZED = Refused(401, {"error": "unauthorized"})
WRONG_USER = Refused(403, {"error": "X-User-ID does not match this token"})


class Store:
    """Database calls of the service, each on its own ``health_device_ingest`` connection."""

    def __init__(self, database: Database):
        self.database = database

    def authenticate(self, digest: str, user_id: str) -> str:
        with self.database.connection("device_ingest") as conn:
            return conn.execute("SELECT status FROM device_sync.authenticate(%s, %s)", (digest, user_id)).fetchone()[
                "status"]

    def store(self, digest: str, user_id: str, batch: protocol.Batch, wake_trigger: str | None, body_gzip: bytes,
              body_sha256: str, body_bytes: int) -> str:
        with self.database.connection("device_ingest") as conn:
            return conn.execute(
                "SELECT device_sync.store_batch(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) AS result",
                (digest, user_id, batch.batch_id, batch.reason, wake_trigger, batch.client_version,
                 json.dumps(batch.line_counts), json.dumps(batch.type_counts), body_gzip, body_sha256,
                 body_bytes)).fetchone()["result"]


def _status_refusal(status: str) -> Refused | None:
    return {"unauthorized": UNAUTHORIZED, "wrong_user": WRONG_USER}.get(status)


def _prepare(raw: bytes, encoding: str | None) -> tuple[protocol.Batch, bytes, str, int]:
    """Decode, validate and drop GPS routes; the stored body is the gzip the app sent (or a new
    gzip of a plain body or of one that held routes)."""
    received = protocol.decode_body(raw, encoding)
    decoded, batch = protocol.without_routes(received, protocol.parse_batch(received))
    verbatim = decoded is received and (encoding or "").strip().lower() == "gzip"
    stored = raw if verbatim else gzip.compress(decoded, 6)
    return batch, stored, hashlib.sha256(decoded).hexdigest(), len(decoded)


class IngestApp:
    """The ASGI application (see the module docstring)."""

    def __init__(self, store, on_shutdown=None):
        self.store = store
        self.on_shutdown = on_shutdown

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    if self.on_shutdown:
                        self.on_shutdown()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        headers: dict[str, list[str]] = {}
        for name, value in scope.get("headers", []):
            headers.setdefault(name.decode("latin-1").lower(), []).append(value.decode("latin-1"))
        try:
            raw = await self._body(receive, headers)
            status, body = await self._route(scope["method"], scope["path"], headers, raw)
        except Refused as refusal:
            status, body = refusal.status, refusal.body
        await self._reply(send, status, body, close=status == 413)

    @staticmethod
    async def _body(receive, headers) -> bytes:
        declared = (headers.get("content-length") or ["0"])[0]
        if not declared.isdigit() or int(declared) > protocol.MAX_BODY:
            raise Refused(413, {"error": "body too large"})
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise Refused(400, {"error": "client disconnected"})
            body.extend(message.get("body", b""))
            if len(body) > protocol.MAX_BODY:
                raise Refused(413, {"error": "body too large"})
            if not message.get("more_body", False):
                return bytes(body)

    async def _route(self, method: str, path: str, headers, raw: bytes) -> tuple[int, dict | None]:
        if path == "/healthz" and method in ("GET", "HEAD"):
            return 200, {"ok": True}
        if path == "/v1/capabilities" and method == "GET":
            protocol.check_version(self._one(headers, "x-puls-protocol"))
            await self._authenticate(headers)
            return 200, CAPABILITIES
        if path == "/v1/batches":
            if method != "POST":
                return 405, {"error": "method not allowed"}
            return await self._batch(headers, raw)
        return 404, {"error": "not found"}

    @staticmethod
    def _one(headers, name: str) -> str | None:
        values = headers.get(name)
        if not values:
            return None
        if len(values) > 1:
            raise protocol.bad(f"{name}: sent more than once")
        return values[0]

    def _credentials(self, headers) -> tuple[str, str]:
        authorization = headers.get("authorization") or []
        if len(authorization) != 1 or not authorization[0][:7].lower() == "bearer ":
            raise UNAUTHORIZED
        token = authorization[0][7:].strip()
        if not TOKEN_SHAPE.match(token):
            raise UNAUTHORIZED
        user = self._one(headers, "x-user-id")
        user_id = protocol.DEFAULT_USER if user is None else protocol.parse_uuid(user.strip(), "X-User-ID")
        return token_sha256(token), user_id

    async def _call(self, function, *args):
        try:
            return await asyncio.to_thread(function, *args)
        except Exception as exc:  # noqa: BLE001 - every storage failure is transient for the app
            if not is_unavailable_error(exc):
                log.error("device ingest storage error: %s", type(exc).__name__)
            raise Refused(503, {"error": "storage unavailable"}) from None

    async def _authenticate(self, headers) -> tuple[str, str]:
        digest, user_id = self._credentials(headers)
        refusal = _status_refusal(await self._call(self.store.authenticate, digest, user_id))
        if refusal:
            raise refusal
        return digest, user_id

    async def _batch(self, headers, raw: bytes) -> tuple[int, dict | None]:
        protocol.check_version(self._one(headers, "x-puls-protocol"))
        digest, user_id = await self._authenticate(headers)
        wake = self._one(headers, "x-wake-id")
        if wake is not None:
            protocol.parse_uuid(wake.strip(), "X-Wake-ID")
        trigger = (self._one(headers, "x-wake-trigger") or "").strip()[:40] or None
        batch, stored, sha, size = await asyncio.to_thread(_prepare, raw, self._one(headers, "content-encoding"))
        if batch.empty:
            return 200, None
        result = await self._call(self.store.store, digest, user_id, batch, trigger, stored, sha, size)
        refusal = _status_refusal(result)
        if refusal:
            raise refusal
        counts = " ".join(f"{k}={v}" for k, v in batch.line_counts.items() if v)
        log.info("batch %s reason=%s wake=%s %s", result, batch.reason, trigger or "-", counts)
        return 200, None

    @staticmethod
    async def _reply(send, status: int, body: dict | None, close: bool = False) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        headers = [(b"content-length", str(len(data)).encode()), (b"cache-control", b"no-store")]
        if body is not None:
            headers.append((b"content-type", b"application/json"))
        if close:
            headers.append((b"connection", b"close"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": data})


def create_app(settings: Settings | None = None, *, database: Database | None = None, store=None) -> IngestApp:
    """Build the service; the database is first used by a request. ``store`` exists for tests."""
    settings = settings or Settings.from_env()
    if store is None:
        database = database or Database(settings, application="device-ingest")
        return IngestApp(Store(database), on_shutdown=database.close)
    return IngestApp(store)
