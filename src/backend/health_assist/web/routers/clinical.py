"""Clinical routes: Lab results and Documents (reader, user and admin; subject-scoped).

| Method | Path                                        | Query                                                   |
|--------|---------------------------------------------|---------------------------------------------------------|
| GET    | /api/clinical/labs                          | `subject`                                               |
| GET    | /api/clinical/labs/{metric}/history         | `start,end` (YYYY-MM-DD), `limit` 1-100 (100), `include_unverified` |
| GET    | /api/clinical/labs/{metric}/summary         | `start,end`                                             |
| GET    | /api/clinical/documents                     | `query`≤200, `kind`, `start,end`, `limit` 1-100 (50), `offset` 0-100000 |
| GET    | /api/clinical/documents/{id}                | `offset` 0-1000000, `limit` 1-8000 (8000)               |
| GET    | /api/clinical/documents/{id}/original       | the original bytes (hash-verified)                      |

Reads use ``health_web_read`` and health_assist/clinical.py. Values come back as stored
(decimal strings, verbatim units, qualifiers and reference text); observations from
reviewed documents carry ``source: "reviewed_document"``, mapped intake lab results
``source: "intake_assay"`` and are returned in separate lists, never merged.

Errors: 400 ``invalid_filter`` (start after end), 404 ``document_not_found`` (unknown,
another subject's or deleted), 404 ``original_unavailable`` (no stored upload and no
matching evidence file), 409 ``integrity_failed`` (stored or evidence bytes differ from
the recorded SHA-256 or size). With the schema not initialized the reads answer their
normal shape with empty lists, and document reads 404.
"""

from __future__ import annotations

from urllib.parse import quote

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import Response

from ... import clinical
from ...db import SCHEMA_MISSING_SQLSTATES
from ..authorization import require, resolve_subject
from ..errors import ApiError
from .profile import IsoDate

router = APIRouter(prefix="/api/clinical", dependencies=[require("reader")], tags=["clinical"])

MetricPath = Path(..., min_length=1, max_length=clinical.METRIC_MAX, pattern=clinical.METRIC_PATTERN)
DocumentId = Path(..., ge=1, le=9223372036854775807)

_ERRORS = {
    "document_not_found": (404, "No such document for this subject."),
    "original_unavailable": (404, "The original file is not available."),
    "integrity_failed": (409, "The original failed its integrity check."),
}


def _read(request: Request, subject_key: str | None, action, empty):
    """Run a read on the read-only login. ``empty()`` answers when the schema is missing."""
    if subject_key is None:
        return empty()
    try:
        with request.app.state.database.connection("web_read") as conn:
            return action(conn)
    except clinical.ClinicalError as exc:
        status, message = _ERRORS[exc.code]
        raise ApiError(status, exc.code, message) from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES:
            return empty()
        raise


def _check_range(start, end) -> None:
    if start and end and start > end:
        raise ApiError(400, "invalid_filter", "start must not be after end.")


def _not_found():
    raise ApiError(404, "document_not_found", "No such document for this subject.")


def _labelled(rows, source):
    return [{**row, "source": source} for row in rows]


# ---- Lab results ----------------------------------------------------------------------------

@router.get("/labs")
def labs(request: Request, subject: str | None = Depends(resolve_subject)):
    """Coverage: ``{items, assay_items}``. ``items``: clinical observations per metric, unit,
    unit status, origin and qualifier with count and first/last date; ``assay_items``:
    verified mapped intake results per canonical metric and unit."""
    def action(conn):
        return {"items": _labelled(clinical.coverage(conn, subject), clinical.SOURCE_REVIEWED),
                "assay_items": clinical.assay_coverage(conn, subject)}
    return _read(request, subject, action, lambda: {"items": [], "assay_items": []})


@router.get("/labs/{metric}/history")
def lab_history(request: Request, metric: str = MetricPath, subject: str | None = Depends(resolve_subject),
                start: IsoDate | None = Query(None), end: IsoDate | None = Query(None),
                limit: int = Query(clinical.HISTORY_LIMIT_DEFAULT, ge=1, le=clinical.HISTORY_LIMIT_MAX),
                include_unverified: bool = Query(False)):
    """``{metric, include_unverified, items, assay_items}``: observation rows (newest first,
    with citations) and, separately, mapped intake results of the same canonical metric."""
    _check_range(start, end)

    def action(conn):
        return {"metric": metric, "include_unverified": include_unverified,
                "items": _labelled(clinical.history(conn, subject, metric, start, end, limit, include_unverified),
                                   clinical.SOURCE_REVIEWED),
                "assay_items": _labelled(clinical.assay_history(conn, subject, metric, start, end, limit),
                                         clinical.SOURCE_ASSAY)}
    return _read(request, subject, action, lambda: {"metric": metric, "include_unverified": include_unverified,
                                                    "items": [], "assay_items": []})


@router.get("/labs/{metric}/summary")
def lab_summary(request: Request, metric: str = MetricPath, subject: str | None = Depends(resolve_subject),
                start: IsoDate | None = Query(None), end: IsoDate | None = Query(None)):
    """``{metric, statistic, items, excluded_count}``: per unit count/min/max/sample mean
    from exact values only, with citations; ``excluded_count`` counts the metric's values
    that are not eligible (reporting limits, unverified, estimates)."""
    _check_range(start, end)

    def action(conn):
        return {"metric": metric, "statistic": clinical.SUMMARY_STATISTIC,
                "items": _labelled(clinical.summary(conn, subject, metric, start, end), clinical.SOURCE_REVIEWED),
                "excluded_count": clinical.summary_exclusions(conn, subject, metric, start, end)}
    return _read(request, subject, action, lambda: {"metric": metric, "statistic": clinical.SUMMARY_STATISTIC,
                                                    "items": [], "excluded_count": 0})


# ---- Documents ------------------------------------------------------------------------------

@router.get("/documents")
def documents(request: Request, subject: str | None = Depends(resolve_subject),
              query: str = Query("", max_length=clinical.BROWSE_QUERY_MAX),
              kind: str | None = Query(None, min_length=1, max_length=100),
              start: IsoDate | None = Query(None), end: IsoDate | None = Query(None),
              limit: int = Query(clinical.BROWSE_PAGE_DEFAULT, ge=1, le=clinical.BROWSE_PAGE_MAX),
              offset: int = Query(0, ge=0, le=clinical.BROWSE_OFFSET_MAX)):
    """``{items, limit, offset, next_offset}``: active documents, newest first."""
    _check_range(start, end)
    return _read(request, subject,
                 lambda conn: clinical.list_documents(conn, subject, query, kind, start, end, limit, offset),
                 lambda: {"items": [], "limit": limit, "offset": offset, "next_offset": None})


@router.get("/documents/{document_id}")
def document(request: Request, document_id: int = DocumentId, subject: str | None = Depends(resolve_subject),
             offset: int = Query(0, ge=0, le=clinical.DOCUMENT_OFFSET_MAX),
             limit: int = Query(clinical.DOCUMENT_TEXT_LIMIT_DEFAULT, ge=1, le=clinical.DOCUMENT_TEXT_LIMIT_MAX)):
    """Metadata, one page of text (``offset``/``next_offset``), linked observations, the
    accepted proposal of an intake-filed document, trust note, and where the original is."""
    documents_dir = request.app.state.settings.documents_dir
    return _read(request, subject, lambda conn: clinical.document_detail(
        conn, subject, document_id, offset, limit, documents_dir), _not_found)


@router.get("/documents/{document_id}/original")
def document_original(request: Request, document_id: int = DocumentId,
                      subject: str | None = Depends(resolve_subject)):
    """The original file: the intake upload from the database, or for a bundle-imported
    document the evidence file under HEALTH_DOCUMENTS_DIR, after the SHA-256 check."""
    documents_dir = request.app.state.settings.documents_dir
    data = _read(request, subject, lambda conn: clinical.original(conn, subject, document_id, documents_dir),
                 _not_found)
    name = quote(data["filename"].replace("/", "_").replace("\\", "_"))
    disposition = "inline" if data["media_type"] else "attachment"
    return Response(data["data"], media_type=data["media_type"] or "application/octet-stream", headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{name}",
        "X-Health-Source-Sha256": data["source_sha256"],
        "X-Health-Original-Source": data["source"],
    })
