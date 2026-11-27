"""Subjects visible to the caller: every subject for admins, their own for others."""

from __future__ import annotations

import psycopg
from fastapi import APIRouter, Depends, Request

from ...db import SCHEMA_MISSING_SQLSTATES
from ..authorization import Caller, current_caller, require

router = APIRouter(prefix="/api", dependencies=[require("reader")], tags=["subjects"])

_COLUMNS = "subject_key, display_name, is_default, home_timezone"


def list_subjects(request: Request, caller: Caller) -> list[dict]:
    """Subjects the caller may see, default first. Empty when the schema is not initialized."""
    query = f"SELECT {_COLUMNS} FROM health.subjects"
    params: tuple = ()
    if caller.principal.subject_key is not None:
        query += " WHERE subject_key = %s"
        params = (caller.principal.subject_key,)
    query += " ORDER BY is_default DESC, subject_key"
    try:
        with request.app.state.database.connection("web_read") as conn:
            return conn.execute(query, params).fetchall()
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return []
        raise


@router.get("/subjects")
def subjects(request: Request, caller: Caller = Depends(current_caller)):
    """``{"subjects": [{subject_key, display_name, is_default, home_timezone}]}``."""
    return {"subjects": list_subjects(request, caller)}
