"""Admin › Access: Google principals and subjects (admin only).

| Method | Path                                  | Body / query                                              |
|--------|---------------------------------------|-----------------------------------------------------------|
| GET    | /api/admin/access/principals          | `include_disabled` (default true)                         |
| POST   | /api/admin/access/principals          | `{identity, role, subject_key}` (auth_method google)      |
| PATCH  | /api/admin/access/principals/{id}     | any of `{role, subject_key, enabled}`                     |
| GET    | /api/admin/access/events              | `principal`, `before`, `limit` 1-200 (50)                 |
| POST   | /api/admin/subjects                   | `{subject_key, display_name, home_timezone?}`             |
| PATCH  | /api/admin/subjects/{key}             | any of `{display_name, home_timezone}`                    |
| POST   | /api/admin/subjects/{key}/default     | `{}`                                                      |

Rules: ``admin`` principals have no subject (they see every subject); ``user`` and
``reader`` need one. A PATCH that makes a principal admin clears its subject; one that
turns an admin into user/reader must name the subject. Rows are never deleted (disable
with ``enabled: false``). An admin cannot change their own principal (the local admin
remains as the recovery path). After every principal change this process's principal
cache is cleared; other processes pick the change up within
``HEALTH_PRINCIPAL_CACHE_SECONDS``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ... import access
from ..authorization import SUBJECT_PATTERN, Caller, current_caller, require
from ..errors import ApiError

router = APIRouter(prefix="/api/admin", dependencies=[require("admin")], tags=["admin-access"])

Role = Literal["admin", "user", "reader"]


def _subject_key(default=...):
    return Field(default, min_length=1, max_length=63, pattern=SUBJECT_PATTERN)

SubjectPath = Path(..., max_length=63, pattern=SUBJECT_PATTERN)
PrincipalId = Path(..., ge=1, le=9223372036854775807)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PrincipalGrant(_Body):
    auth_method: Literal["google"] = "google"
    identity: str = Field(min_length=3, max_length=254, description="verified Google email")
    role: Role
    subject_key: str | None = _subject_key(None)


class PrincipalChange(_Body):
    role: Role | None = None
    subject_key: str | None = _subject_key(None)
    enabled: bool | None = None


class SubjectCreate(_Body):
    subject_key: str = _subject_key()
    display_name: str = Field(min_length=1, max_length=200)
    home_timezone: str = Field("UTC", min_length=1, max_length=64)


class SubjectChange(_Body):
    display_name: str | None = Field(None, min_length=1, max_length=200)
    home_timezone: str | None = Field(None, min_length=1, max_length=64)


_MESSAGES = {
    "principal_not_found": (404, "No such principal."),
    "principal_exists": (409, "This account already has a principal. Change it instead."),
    "invalid_principal": (400, "Admins have no subject; users and readers need one."),
    "subject_not_found": (404, "No such subject."),
    "subject_exists": (409, "A subject with this key already exists."),
    "invalid_subject": (400, "The subject values are not valid (display name 1-200 characters, IANA time zone)."),
}


def _run(request: Request, login: str, action, created: bool = False):
    try:
        with request.app.state.database.connection(login) as conn:
            result = action(conn)
    except access.AccessError as exc:
        status, message = _MESSAGES[exc.code]
        raise ApiError(status, exc.code, message) from None
    if created:
        return JSONResponse(jsonable_encoder(result), status_code=201)
    return result


def _principals_changed(request: Request) -> None:
    clear = getattr(request.app.state.principals, "clear", None)
    if clear is not None:
        clear()


# ---- Principals -----------------------------------------------------------------------------

@router.get("/access/principals")
def list_principals(request: Request, include_disabled: bool = Query(True)):
    """``{"items": [...]}``; the local administrator is not stored and not listed."""
    return {"items": _run(request, "web_read", lambda conn: access.list_principals(conn, include_disabled))}


@router.post("/access/principals")
def grant(body: PrincipalGrant, request: Request, caller: Caller = Depends(current_caller)):
    """Create a principal (201)."""
    response = _run(request, "web_write", lambda conn: access.create_principal(
        conn, body.identity, body.role, body.subject_key, caller.identity.key, body.auth_method), created=True)
    _principals_changed(request)
    return response


@router.patch("/access/principals/{principal_id}")
def change_principal(body: PrincipalChange, request: Request, principal_id: int = PrincipalId,
                     caller: Caller = Depends(current_caller)):
    """Change role, subject or enabled flag; unspecified fields keep their value."""
    fields = body.model_fields_set
    if not fields:
        raise ApiError(400, "invalid_principal", "Nothing to change.")

    def change(conn):
        current = access.get_principal(conn, principal_id)
        if caller.identity.method == current["auth_method"] and caller.identity.name == current["identity"]:
            raise ApiError(409, "own_principal", "You cannot change your own access.")
        role = body.role if "role" in fields and body.role is not None else current["role"]
        if "subject_key" in fields:
            subject = body.subject_key
        elif role == "admin":
            subject = None  # becoming admin: all subjects
        else:
            subject = current["subject_key"]
        if role != "admin" and subject is None:
            raise access.InvalidPrincipal("user and reader need a subject")
        enabled = body.enabled if "enabled" in fields and body.enabled is not None else current["enabled"]
        return access.update_principal(conn, principal_id, role, subject, enabled, caller.identity.key)

    result = _run(request, "web_write", change)
    _principals_changed(request)
    return result


@router.get("/access/events")
def principal_events(request: Request, principal: int | None = Query(None, ge=1, le=9223372036854775807),
                     before: int | None = Query(None, ge=1, le=9223372036854775807),
                     limit: int = Query(access.EVENT_PAGE_DEFAULT, ge=1, le=access.EVENT_PAGE_MAX)):
    """Principal audit, newest first: ``{items, next_cursor}``."""
    return _run(request, "web_write", lambda conn: access.principal_events(conn, principal, before, limit))


# ---- Subjects -------------------------------------------------------------------------------

@router.post("/subjects")
def create_subject(body: SubjectCreate, request: Request, caller: Caller = Depends(current_caller)):
    """Create a subject (201); it never becomes the default here."""
    return _run(request, "web_write", lambda conn: access.create_subject(
        conn, body.subject_key, body.display_name, body.home_timezone, caller.identity.key), created=True)


@router.patch("/subjects/{subject_key}")
def change_subject(body: SubjectChange, request: Request, subject_key: str = SubjectPath,
                   caller: Caller = Depends(current_caller)):
    """Change the display name and/or home time zone."""
    if body.display_name is None and body.home_timezone is None:
        raise ApiError(400, "invalid_subject", "Nothing to change.")
    return _run(request, "web_write", lambda conn: access.update_subject(
        conn, subject_key, body.display_name, body.home_timezone, caller.identity.key))


@router.post("/subjects/{subject_key}/default")
def make_default(request: Request, subject_key: str = SubjectPath, caller: Caller = Depends(current_caller)):
    """Make the subject the default; the previous default is cleared."""
    return _run(request, "web_write", lambda conn: access.set_default_subject(conn, subject_key,
                                                                              caller.identity.key))
