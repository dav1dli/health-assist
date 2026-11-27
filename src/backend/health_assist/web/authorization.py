"""Route requirements and subject scoping.

Every API route must declare what it requires, normally once per router:

    router = APIRouter(dependencies=[require("reader")])

Requirements, from weakest to strongest:

| Requirement  | Meaning                                                           |
|--------------|-------------------------------------------------------------------|
| `public`     | nothing (only `/api/healthz`)                                     |
| `identified` | a verified proxy identity; role may be none (`/api/status`, `/api/me`) |
| `reader`     | role reader, user or admin                                        |
| `user`       | role user or admin                                                |
| `admin`      | role admin                                                        |

``check_route_requirements`` runs when the app is built and refuses to start if any
route lacks a requirement, so a forgotten check cannot ship silently.

Subject scoping: a user or reader only ever sees their own subject; an admin sees the
subject named by ``?subject=`` or, without it, the default subject. The subject never
comes from a request body.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, Query, Request
from fastapi.routing import APIRoute, iter_route_contexts

from ..db import SCHEMA_MISSING_SQLSTATES
from .errors import ApiError
from .identity import Identity
from .principals import Principal

Requirement = Literal["public", "identified", "reader", "user", "admin"]
ROLE_RANK = {"reader": 1, "user": 2, "admin": 3}
SUBJECT_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"

_MARKER = "__health_requirement__"


@dataclass(frozen=True)
class Caller:
    """The verified identity and its principal (role + bound subject)."""

    identity: Identity
    principal: Principal

    @property
    def role(self) -> str:
        return self.principal.role


def current_identity(request: Request) -> Identity:
    """The identity set by BoundaryMiddleware (absent only on public paths)."""
    identity = getattr(request.state, "identity", None)
    if identity is None:
        raise ApiError(401, "unauthenticated", "Sign-in is required.")
    return identity


def require(requirement: Requirement):
    """Dependency enforcing ``requirement``; for role requirements it stores the
    ``Caller`` in ``request.state.caller`` for later dependencies and routes."""
    if requirement not in ("public", "identified", *ROLE_RANK):
        raise ValueError(f"unknown requirement {requirement}")

    def check(request: Request):
        if requirement == "public":
            return None
        identity = current_identity(request)
        if requirement == "identified":
            return identity
        principal = request.app.state.principals.lookup(identity)
        if principal is None:
            raise ApiError(403, "no_access", "This account has no access. Ask an administrator.")
        if ROLE_RANK[principal.role] < ROLE_RANK[requirement]:
            raise ApiError(403, "forbidden", "Your role does not allow this.")
        caller = Caller(identity, principal)
        request.state.caller = caller
        return caller

    setattr(check, _MARKER, requirement)
    check.__name__ = f"require_{requirement}"
    return Depends(check)


def current_caller(request: Request) -> Caller:
    """The Caller stored by a role requirement on this route."""
    caller = getattr(request.state, "caller", None)
    if caller is None:  # a programming error: the route has no role requirement
        raise RuntimeError("current_caller used on a route without a role requirement")
    return caller


def api_routes(app: FastAPI) -> list[tuple[str, set[str], object]]:
    """Every API route of the app as (path, methods, effective dependant), including
    routes of included routers (with the dependencies added when including them)."""
    found = []
    for context in iter_route_contexts(app.routes):
        if isinstance(context.original_route, APIRoute):
            found.append((context.path, set(context.methods or ()), context.dependant))
    return found


def route_requirements(dependant) -> set[str]:
    """All requirements declared on a route's dependant (router- and route-level)."""
    found, stack = set(), [dependant]
    while stack:
        dependant = stack.pop()
        requirement = getattr(dependant.call, _MARKER, None)
        if requirement:
            found.add(requirement)
        stack.extend(dependant.dependencies)
    return found


def check_route_requirements(app: FastAPI) -> None:
    """Refuse to build an app with an API route that declares no requirement, or a
    public route other than the liveness check."""
    missing, public = [], []
    for path, methods, dependant in api_routes(app):
        requirements = route_requirements(dependant)
        name = f"{sorted(methods)} {path}"
        if not requirements:
            missing.append(name)
        elif requirements == {"public"} and path != "/api/healthz":
            public.append(name)
    if missing:
        raise RuntimeError("API routes without an access requirement: " + ", ".join(missing))
    if public:
        raise RuntimeError("only /api/healthz may be public; also public: " + ", ".join(public))


# ---- Subject scoping ------------------------------------------------------------------------

def _subject_exists(conn, subject_key: str) -> bool:
    return conn.execute("SELECT 1 FROM health.subjects WHERE subject_key = %s", (subject_key,)).fetchone() is not None


def _default_subject(conn) -> str | None:
    row = conn.execute("SELECT subject_key FROM health.subjects WHERE is_default").fetchone()
    return row["subject_key"] if row else None


def resolve_subject_for(request: Request, caller: Caller, requested: str | None) -> str | None:
    """The subject this request may see. None only when the schema is not initialized
    (read routes then answer with empty results)."""
    if caller.principal.subject_key is not None:  # user / reader: bound to one subject
        if requested is not None and requested != caller.principal.subject_key:
            raise ApiError(403, "subject_forbidden", "You can only see your own subject.")
        return caller.principal.subject_key
    try:
        with request.app.state.database.connection("web_read") as conn:
            if requested is None:
                return _default_subject(conn)
            if not _subject_exists(conn, requested):
                raise ApiError(404, "subject_not_found", "No such subject.")
            return requested
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return None
        raise


def resolve_subject(
    request: Request,
    subject: str | None = Query(None, max_length=63, pattern=SUBJECT_PATTERN,
                                description="Subject to view (admins only; others see their own)"),
) -> str | None:
    """Dependency for data routes: the subject key scoped by the caller's role."""
    return resolve_subject_for(request, current_caller(request), subject)
