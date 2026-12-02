"""The request boundary: one ASGI middleware that runs before any route.

In order, for every HTTP request:

1. ``Host`` must be allowed (else 421 ``host_not_allowed``); an ``Origin`` header, when
   present, must be allowed (else 403 ``origin_not_allowed``).
2. For ``/api/*`` except ``/api/healthz``: the proxy identity is verified (identity.py)
   and stored in ``request.state.identity`` (else 401 with the specific code).
3. Per-identity rate limit: reads (GET/HEAD) and writes (all other methods) have
   separate windows (429 ``rate_limited``).
4. Writes must send JSON (415 ``json_required``) no larger than the body cap
   (413 ``request_too_large``). Two paths differ: an intake upload sends the file as
   ``application/octet-stream`` (415 ``octet_stream_required``) of at most 10 MiB, and an
   intake proposal is JSON of at most 512 KiB (``BODY_RULES``).
5. Security headers are added to every response, including static files and errors;
   ``Cache-Control: no-store`` unless the response chose its own caching.
6. Any exception escaping the app becomes a 500 envelope; its text is never sent.
"""

from __future__ import annotations

import ipaddress
import logging
import re

from ..config import Settings, is_loopback
from .errors import envelope, error_for_exception
from .identity import Identity, IdentityError, ProxyTokens, parse_identity
from .limits import RateLimiter

log = logging.getLogger(__name__)

SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy",
     b"default-src 'self'; img-src 'self' blob:; style-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; "
     b"connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
)

_SECURITY_HEADER_NAMES = frozenset(name for name, _ in SECURITY_HEADERS)

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
PUBLIC_API_PATHS = frozenset({"/api/healthz"})

# Write paths with their own body rule: (path pattern, content type, largest body). Every
# other write is JSON up to HEALTH_MAX_BODY_BYTES.
BODY_RULES = (
    (re.compile(r"^/api/intake/uploads$"), b"application/octet-stream", 10 * 1024 * 1024),
    (re.compile(r"^/api/intake/documents/[^/]+/proposals$"), b"application/json", 512 * 1024),
    (re.compile(r"^/api/intake/documents/[^/]+/transcriptions$"), b"application/json", 1024 * 1024),
    (re.compile(r"^/api/clinical/mappings$"), b"application/json", 128 * 1024),
)

_IDENTITY_MESSAGES = {
    "identity_missing": "Sign-in is required.",
    "identity_duplicated": "The request carries conflicting identity headers.",
    "identity_malformed": "The request identity is malformed.",
    "proxy_token_invalid": "The request did not come through the trusted proxy.",
    "dev_identity_not_loopback": "Development identity is only served on a loopback address.",
}


def _host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    """``name`` entries match any port; ``name:port`` entries match exactly."""
    if not host:
        return False
    if host in allowed:
        return True
    name = host.split("]")[0] + "]" if host.startswith("[") else host.split(":")[0]
    return name in allowed


class BoundaryMiddleware:
    """See the module docstring."""

    def __init__(self, app, settings: Settings, tokens: ProxyTokens):
        self.app = app
        self.settings = settings
        self.tokens = tokens
        self.origins = settings.effective_origins()
        self.read_limit = RateLimiter(settings.read_rate_limit)
        self.write_limit = RateLimiter(settings.write_rate_limit)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = False

        async def send_with_headers(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in _SECURITY_HEADER_NAMES]
                headers.extend(SECURITY_HEADERS)
                if not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        async def reject(status: int, code: str, message: str, headers: dict | None = None):
            await envelope(status, code, message, headers)(scope, receive, send_with_headers)

        try:
            error = self._check_request(scope)
            if error:
                return await reject(*error)
            if scope["method"] not in READ_METHODS and scope["path"].startswith("/api/"):
                body = await self._read_body(scope, receive)
                if isinstance(body, tuple):
                    return await reject(*body)
                receive = _replay(body, receive)
            await self.app(scope, receive, send_with_headers)
        except Exception as exc:  # noqa: BLE001 - the boundary must never leak exception text
            api_error = error_for_exception(exc)
            if started:
                log.error("exception after the response started: %s", type(exc).__name__)
                return
            await reject(api_error.status, api_error.code, api_error.message, api_error.headers)

    def _check_request(self, scope) -> tuple | None:
        """Host/Origin, identity and rate limit. Returns reject() arguments or None."""
        headers = scope.get("headers", [])
        hosts = [v for k, v in headers if k == b"host"]
        host = hosts[0].decode("latin-1").strip().lower() if len(hosts) == 1 else ""
        if not _host_allowed(host, self.settings.allowed_hosts):
            return (421, "host_not_allowed", "This host name is not served here.")
        origins = [v for k, v in headers if k == b"origin"]
        if origins and (len(origins) > 1 or origins[0].decode("latin-1").strip().lower() not in self.origins):
            return (403, "origin_not_allowed", "Cross-origin requests are not allowed.")

        path = scope["path"]
        if not (path == "/api" or path.startswith("/api/")) or path in PUBLIC_API_PATHS:
            return None
        try:
            identity = self._identity(scope)
        except IdentityError as exc:
            return (401, exc.code, _IDENTITY_MESSAGES.get(exc.code, "Sign-in is required."))
        scope.setdefault("state", {})["identity"] = identity

        limiter = self.read_limit if scope["method"] in READ_METHODS else self.write_limit
        if not limiter.allow(identity.key):
            return (429, "rate_limited", "Too many requests. Try again later.", {"Retry-After": "60"})
        return None

    def _identity(self, scope) -> Identity:
        dev = self.settings.dev_identity
        if dev is None:
            return parse_identity(scope.get("headers", []), self.tokens)
        # Development identity: only for connections that arrived on a loopback address.
        server = scope.get("server") or (None, None)
        if server[0] and _looks_like_ip(server[0]) and not is_loopback(server[0]):
            raise IdentityError("dev_identity_not_loopback")
        return Identity(dev[0], dev[1])  # type: ignore[arg-type]

    async def _read_body(self, scope, receive):
        """Buffer a write body after checking type and size; returns bytes or reject() args."""
        headers = dict((k.lower(), v) for k, v in scope.get("headers", []))
        content_type = headers.get(b"content-type", b"").split(b";")[0].strip().lower()
        has_body = headers.get(b"content-length", b"0") not in (b"0", b"") or b"transfer-encoding" in headers
        expected, limit = b"application/json", self.settings.max_body_bytes
        for pattern, rule_type, rule_limit in BODY_RULES:
            if scope["method"] == "POST" and pattern.match(scope["path"]):
                expected, limit = rule_type, rule_limit
                break
        if (has_body or scope["method"] in ("POST", "PUT", "PATCH")) and content_type != expected:
            if expected == b"application/octet-stream":
                return (415, "octet_stream_required", "Send the file itself as application/octet-stream.")
            return (415, "json_required", "The request body must be JSON.")
        try:
            if int(headers.get(b"content-length", b"0") or 0) > limit:
                return (413, "request_too_large", "The request body is too large.")
        except ValueError:
            return (400, "bad_request", "The request is malformed.")
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return (400, "bad_request", "The client disconnected.")
            body.extend(message.get("body", b""))
            if len(body) > limit:
                return (413, "request_too_large", "The request body is too large.")
            if not message.get("more_body", False):
                return bytes(body)


def _looks_like_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _replay(body: bytes, receive):
    """A receive() that yields the buffered body once, then defers to the server."""
    delivered = False

    async def replay():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay
