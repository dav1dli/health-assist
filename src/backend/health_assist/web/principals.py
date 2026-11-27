"""Map a verified identity to a role and a subject (web-app.md §5.3, data-model.md §9.7).

* ``local`` identities are always ``admin`` (all subjects); no database lookup.
* ``google`` identities need an enabled row in ``access.principals``; the lookup runs as
  ``health_web_read`` and is cached briefly so role changes apply within the cache time.
* Anything else has no role.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Literal, Protocol

import psycopg

from ..db import SCHEMA_MISSING_SQLSTATES, Database
from .identity import Identity

Role = Literal["admin", "user", "reader"]


@dataclass(frozen=True)
class Principal:
    """Role and subject of an identity. ``subject_key`` is None for admins (all subjects)."""

    role: Role
    subject_key: str | None


LOCAL_ADMIN = Principal("admin", None)


class PrincipalDirectory(Protocol):
    def lookup(self, identity: Identity) -> Principal | None:
        """Principal of the identity, or None (no access). Raises a database-unavailable
        error when the answer cannot be determined."""


class DatabasePrincipals:
    """``access.principals`` lookups with a short time-to-live cache."""

    def __init__(self, database: Database, ttl_seconds: float, clock: Callable[[], float] = time.monotonic):
        self.database = database
        self.ttl = ttl_seconds
        self.clock = clock
        self._cache: dict[str, tuple[float, Principal | None]] = {}
        self._lock = threading.Lock()
        self.queries = 0  # number of database lookups (for tests and diagnostics)

    def lookup(self, identity: Identity) -> Principal | None:
        if identity.method == "local":
            return LOCAL_ADMIN
        now = self.clock()
        with self._lock:
            cached = self._cache.get(identity.name)
            if cached and cached[0] > now:
                return cached[1]
        principal = self._query(identity.name)
        with self._lock:
            if len(self._cache) > 1024:
                self._cache.clear()
            self._cache[identity.name] = (now + self.ttl, principal)
        return principal

    def _query(self, email: str) -> Principal | None:
        self.queries += 1
        try:
            with self.database.connection("web_read") as conn:
                row = conn.execute(
                    "SELECT role, subject_key FROM access.principals "
                    "WHERE auth_method = 'google' AND identity = %s AND enabled",
                    (email,),
                ).fetchone()
        except psycopg.Error as exc:
            # An empty schema has no principals: nobody but the local admin has access.
            if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
                return None
            raise
        return Principal(row["role"], row["subject_key"]) if row else None

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
