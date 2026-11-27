"""Who is calling: the identity asserted by the proxy (web-app.md §5.2).

Nginx authenticates and then overwrites three headers on every proxied request:

| Header                 | Value                                                   |
|------------------------|---------------------------------------------------------|
| `X-Health-Auth-Method` | `google` (main listener) or `local` (local-admin listener) |
| `X-Health-Subject`     | verified Google email, or the Basic Auth user name      |
| `X-Health-Proxy-Token` | shared secret proving the request came through nginx    |

Each listener has its own token, so the token also marks the listener: `local` is only
accepted with the local-admin token and `google` only with the main token. Every header
must appear exactly once; anything else (missing, repeated, malformed, wrong token) is
rejected. No other header (`X-Forwarded-Email`, `X-Auth-Request-*`, `Authorization`, ...)
is ever read.
"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from typing import Literal

from ..config import ConfigError, Settings, read_secret

AuthMethod = Literal["google", "local"]

HEADER_METHOD = b"x-health-auth-method"
HEADER_SUBJECT = b"x-health-subject"
HEADER_TOKEN = b"x-health-proxy-token"

_LOCAL_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_EMAIL = re.compile(r"^[^@\s\x00-\x1f\x7f]{1,64}@[A-Za-z0-9.-]{1,253}$")


@dataclass(frozen=True)
class Identity:
    """A verified caller. ``name`` is the lower-cased email (google) or the user name (local)."""

    method: AuthMethod
    name: str

    @property
    def key(self) -> str:
        """``google:<email>`` / ``local:<name>``: rate-limit key and audit actor."""
        return f"{self.method}:{self.name}"


class IdentityError(Exception):
    """The request does not carry a valid proxy identity. ``code`` is safe to return."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ProxyTokens:
    """The expected token per auth method, read once at startup."""

    def __init__(self, settings: Settings):
        self._tokens: dict[str, bytes] = {}
        if settings.dev_identity is not None:
            return
        self._tokens["google"] = read_secret(settings.proxy_token_file, "HEALTH_PROXY_TOKEN_FILE", 32).encode()
        try:
            local = read_secret(settings.local_proxy_token_file, "HEALTH_LOCAL_PROXY_TOKEN_FILE", 32).encode()
        except ConfigError:
            local = None  # local sign-in disabled
        if local is not None:
            if hmac.compare_digest(local, self._tokens["google"]):
                raise ConfigError("HEALTH_LOCAL_PROXY_TOKEN_FILE must hold a different token than HEALTH_PROXY_TOKEN_FILE")
            self._tokens["local"] = local

    def matches(self, method: str, token: bytes) -> bool:
        expected = self._tokens.get(method)
        # compare_digest runs in time independent of where the values differ.
        return expected is not None and hmac.compare_digest(token, expected)


def _single(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    values = [value for key, value in headers if key.lower() == name]
    if not values:
        raise IdentityError("identity_missing")
    if len(values) > 1:
        raise IdentityError("identity_duplicated")
    return values[0]


def parse_identity(headers: list[tuple[bytes, bytes]], tokens: ProxyTokens) -> Identity:
    """Verify the proxy headers of one request (raw ASGI header list) -> Identity."""
    method_raw = _single(headers, HEADER_METHOD)
    subject_raw = _single(headers, HEADER_SUBJECT)
    token = _single(headers, HEADER_TOKEN)
    if len(token) > 512 or len(subject_raw) > 254:
        raise IdentityError("identity_malformed")
    try:
        method = method_raw.decode("ascii").strip()
        subject = subject_raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise IdentityError("identity_malformed") from None
    if method not in ("google", "local"):
        raise IdentityError("identity_malformed")
    if not tokens.matches(method, token):
        raise IdentityError("proxy_token_invalid")
    if method == "google":
        subject = subject.lower()
        if not _EMAIL.match(subject):
            raise IdentityError("identity_malformed")
    elif not _LOCAL_NAME.match(subject):
        raise IdentityError("identity_malformed")
    return Identity(method, subject)  # type: ignore[arg-type]
