"""Overview route (reader, user and admin; subject-scoped).

``GET /api/overview`` answers a fixed shape, also on an empty database::

    {"subject": key | null,
     "clinical": {"latest_labs": [...], "recent_documents": [...]},
     "wellbeing": {"available": false}}

``latest_labs`` items: ``{id, metric, value_num, value_text, qualifier, unit, origin,
reference_text, date, time_precision, domain: "clinical", source: "reviewed_document"}``
(the newest valid, confirmed-unit value per metric and unit). ``recent_documents`` items:
``{document_id, filename, kind, date, imported_at, domain: "clinical", source}`` with
``source`` ``bundle_import`` or ``intake_upload``. The Wellbeing slice replaces
``{"available": false}`` with its own latest values; until then clients must treat the
wellbeing part as absent.
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter, Depends, Request

from ... import clinical
from ...db import SCHEMA_MISSING_SQLSTATES
from ..authorization import require, resolve_subject

router = APIRouter(prefix="/api/overview", dependencies=[require("reader")], tags=["overview"])


def empty_overview(subject: str | None = None) -> dict:
    return {"subject": subject, "clinical": {"latest_labs": [], "recent_documents": []},
            "wellbeing": {"available": False}}


@router.get("")
def overview(request: Request, subject: str | None = Depends(resolve_subject)):
    """Latest clinical values and recent documents of the subject."""
    if subject is None:
        return empty_overview()
    try:
        with request.app.state.database.connection("web_read") as conn:
            return {**empty_overview(subject), "clinical": clinical.overview(conn, subject)}
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return empty_overview()
        raise
