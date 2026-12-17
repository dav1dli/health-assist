"""Clinical stats and assay mapping (docs/spec/clinical-stats.md). Subject-scoped.

| Method | Path | Role | Purpose |
|---|---|---|---|
| GET | /api/clinical/stats | reader | The metabolic panel: per metric the combined, classified values, latest value, bands, goals, source, exclusions |
| GET | /api/clinical/mappings | reader | Unmapped lab names of accepted intake documents (with the automatic rules' status and hint; `?document_id=` one document), the count needing a decision, unlinked imported metric keys, active mappings and links, the panel metrics |
| POST | /api/clinical/mappings | user | `{contexts, canonical_metric, reason}`: map lab names (exact contexts) to a metric and apply to the matching lines |
| POST | /api/clinical/mappings/auto | user | `{}`: apply the automatic rules to every unmapped accepted line (as on acceptance) |
| POST | /api/clinical/mappings/{mapping_id}/versions/{version}/revoke | user | `{reason}` |
| POST | /api/clinical/metric-links | user | `{observation_metric, canonical_metric, reason}` |
| POST | /api/clinical/metric-links/{id}/revoke | user | `{reason}` |

Mappings and links are global definitions (like the bundled ones); applications are per subject.
Errors: 409 `mapping_refused` (the message says why), 400 `invalid_metric`.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ... import assay_mapping, clinical_stats
from ...clinical_reference import PANEL, PANEL_KEYS
from ...db import SCHEMA_MISSING_SQLSTATES
from ..authorization import Caller, current_caller, require, resolve_subject
from ..errors import ApiError, schema_not_initialized

read_router = APIRouter(prefix="/api/clinical", dependencies=[require("reader")], tags=["clinical-stats"])
write_router = APIRouter(prefix="/api/clinical", dependencies=[require("user")], tags=["clinical-stats"])

MetricKey = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[a-z][a-z0-9_.]*$")]
Reason = Annotated[str, Field(min_length=5, max_length=2000)]


def _need(subject):
    if subject is None:
        raise schema_not_initialized()
    return subject


def _run(request: Request, login: str, action):
    try:
        with request.app.state.database.connection(login) as conn:
            return action(conn)
    except assay_mapping.MappingError as exc:
        raise ApiError(409, "mapping_refused", str(exc)) from None
    except ValueError as exc:
        raise ApiError(400, "invalid_metric", str(exc)) from None
    except psycopg.Error as exc:
        if exc.sqlstate in SCHEMA_MISSING_SQLSTATES or exc.sqlstate == "42883":
            raise schema_not_initialized() from None
        raise


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Context(Strict):
    alias: Annotated[str, Field(min_length=1, max_length=500)]
    unit: str | None = Field(None, max_length=200)
    specimen: str | None = Field(None, max_length=200)
    method: str | None = Field(None, max_length=200)
    laboratory: str | None = Field(None, max_length=200)
    reference_text: str | None = Field(None, max_length=2000)


class MappingIn(Strict):
    contexts: list[Context] = Field(min_length=1, max_length=50)
    canonical_metric: MetricKey
    reason: Reason | None = None


class ReasonIn(Strict):
    reason: Reason


class LinkIn(Strict):
    observation_metric: MetricKey
    canonical_metric: MetricKey
    reason: Reason | None = None


@read_router.get("/stats")
def stats(request: Request, subject: str | None = Depends(resolve_subject)):
    """The metabolic panel of the subject (every metric, with or without values)."""
    return _run(request, "web_read", lambda conn: clinical_stats.panel(conn, _need(subject)))


@read_router.get("/mappings")
def mappings(request: Request, subject: str | None = Depends(resolve_subject),
             document_id: uuid.UUID | None = Query(None)):
    """What the mapping step shows, plus the panel metrics to map to."""
    def read(conn):
        result = assay_mapping.overview(conn, _need(subject), PANEL_KEYS, document_id)
        result["panel"] = [{"key": m.key, "label": m.label, "display_unit": m.display_unit,
                            "accepted_units": sorted(m.units)} for m in PANEL]
        return result
    return _run(request, "web_read", read)


@write_router.post("/mappings", status_code=201)
def create_mapping(body: MappingIn, request: Request, subject: str | None = Depends(resolve_subject),
                   caller: Caller = Depends(current_caller)):
    return _run(request, "web_write", lambda conn: assay_mapping.create_mappings(
        conn, _need(subject), [c.model_dump() for c in body.contexts], body.canonical_metric, body.reason,
        caller.identity.key))


class Empty(Strict):
    pass


@write_router.post("/mappings/auto")
def auto_mappings(body: Empty, request: Request, subject: str | None = Depends(resolve_subject),
                  caller: Caller = Depends(current_caller)):
    """Assign every unmapped accepted lab line a rule covers (docs/spec/clinical-stats.md §3.1)."""
    return _run(request, "web_write", lambda conn: assay_mapping.auto_assign_all(conn, _need(subject),
                                                                                 caller.identity.key))


@write_router.post("/mappings/{mapping_id}/versions/{version}/revoke")
def revoke_mapping(body: ReasonIn, request: Request, mapping_id: uuid.UUID = Path(...),
                   version: int = Path(..., ge=1), caller: Caller = Depends(current_caller)):
    return _run(request, "web_write", lambda conn: assay_mapping.revoke_mapping(
        conn, mapping_id, version, body.reason, caller.identity.key))


@write_router.post("/metric-links", status_code=201)
def link_metric(body: LinkIn, request: Request, caller: Caller = Depends(current_caller)):
    return _run(request, "web_write", lambda conn: assay_mapping.link_metric(
        conn, body.observation_metric, body.canonical_metric, body.reason, caller.identity.key))


@write_router.post("/metric-links/{link_id}/revoke")
def unlink_metric(body: ReasonIn, request: Request, link_id: int = Path(..., ge=1),
                  caller: Caller = Depends(current_caller)):
    return _run(request, "web_write", lambda conn: assay_mapping.unlink_metric(conn, link_id, body.reason,
                                                                               caller.identity.key))
