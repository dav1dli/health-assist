"""Overview route (reader, user and admin; subject-scoped).

``GET /api/overview`` answers a fixed shape, also on an empty database::

    {"subject": key | null,
     "quiet_phones": [{"label", "last_upload_at"}],
     "clinical": {"latest_labs": [...], "recent_documents": [...]},
     "wellbeing": {"available": bool, "today", "weight", "blood_pressure", "sleep",
                   "activity": {"goals", "today", "yesterday"}, "resting_heart_rate", "spo2", "body"}}

``quiet_phones``: paired phones of the subject without an upload for two days
(device_sync/admin.py ``phones``); empty when all is well.

``latest_labs`` items: ``{id, metric, value_num, value_text, qualifier, unit, origin,
reference_text, date, time_precision, domain: "clinical", source: "reviewed_document"}``
(the newest valid, confirmed-unit value per metric and unit). ``recent_documents`` items:
``{document_id, filename, kind, date, imported_at, domain: "clinical", source}`` with
``source`` ``bundle_import`` or ``intake_upload``.

The wellbeing part (wellbeing/views.py ``overview``): latest weight with BMI and adult
category, latest blood pressure with its category, last night's sleep, today's and
yesterday's activity against the goals, resting heart rate, latest SpO2 and the latest
body-composition values. Every value carries ``date``, ``source_key``, ``source`` (ingest
source) and ``domain: "wellbeing"``; absent values are ``null`` and ``available`` is false
when there is nothing at all, so the keys are the same on empty data.
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter, Depends, Request

from ... import clinical
from ...db import SCHEMA_MISSING_SQLSTATES
from ...device_sync import admin as device_sync
from ...wellbeing import views as wellbeing_views
from ..authorization import require, resolve_subject

router = APIRouter(prefix="/api/overview", dependencies=[require("reader")], tags=["overview"])


def empty_overview(subject: str | None = None) -> dict:
    return {"subject": subject, "quiet_phones": [], "clinical": {"latest_labs": [], "recent_documents": []},
            "wellbeing": wellbeing_views.empty_overview()}


@router.get("")
def overview(request: Request, subject: str | None = Depends(resolve_subject)):
    """Latest clinical values, recent documents and latest wellbeing values of the subject."""
    if subject is None:
        return empty_overview()
    try:
        with request.app.state.database.connection("web_read") as conn:
            part = clinical.overview(conn, subject)
            quiet = [{"label": phone["label"], "last_upload_at": phone["last_upload_at"]}
                     for phone in device_sync.phones(conn, subject) if phone["quiet"]]
        with request.app.state.database.connection("web_read") as conn:
            return {"subject": subject, "quiet_phones": quiet, "clinical": part,
                    "wellbeing": wellbeing_views.overview(conn, subject)}
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return empty_overview()
        raise
