"""System routes: liveness, database status and the caller's own identity."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query, Request

from ... import __version__
from ...db import classify, is_unavailable_error
from ..authorization import SUBJECT_PATTERN, Caller, current_identity, require, resolve_subject_for
from .subjects import list_subjects

log = logging.getLogger(__name__)

public = APIRouter(prefix="/api", dependencies=[require("public")], tags=["system"])
identified = APIRouter(prefix="/api", dependencies=[require("identified")], tags=["system"])


@public.get("/healthz")
def healthz():
    """Liveness only: the process answers. Never touches the database."""
    return {"status": "alive", "app_version": __version__}


@identified.get("/status")
def status(request: Request):
    """Database state for the UI's start-up gate. Always 200; no role lookup."""
    result = classify(request.app.state.settings)
    return {"app_version": __version__, "database": result.state, "schema_version": result.schema_version}


@identified.get("/me")
def me(request: Request, subject: str | None = Query(None, max_length=63, pattern=SUBJECT_PATTERN)):
    """Who the caller is, their role (null = no access) and the subject they see.

    Admins also get every subject (for the subject switcher). When the database is
    unavailable only the local admin has a role; subject fields are then null.
    """
    identity = current_identity(request)
    body = {"identity": identity.name, "auth_method": identity.method, "role": None, "subject": None}
    try:
        principal = request.app.state.principals.lookup(identity)  # local: admin, no DB
    except Exception as exc:
        if not is_unavailable_error(exc):
            raise
        return body  # cannot resolve a Google account without the database
    if principal is None:
        return body
    body["role"] = principal.role
    caller = Caller(identity, principal)
    try:
        body["subject"] = resolve_subject_for(request, caller, subject)
        if principal.role == "admin":
            body["subjects"] = list_subjects(request, caller)
    except Exception as exc:
        if not is_unavailable_error(exc):
            raise
        body["subject"] = principal.subject_key
    return body
