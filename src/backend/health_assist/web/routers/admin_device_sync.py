"""Admin › Device sync: the PulsHealth public URL and tier, and the phones' connections.

| Method | Path                                              | Body                         |
|--------|---------------------------------------------------|------------------------------|
| GET    | /api/admin/device-sync                            |                              |
| PUT    | /api/admin/device-sync/settings                   | `{public_url, tier}`         |
| POST   | /api/admin/device-sync/connections                | `{subject_key, label}`       |
| GET    | /api/admin/device-sync/connections/{id}/types     |                              |
| POST   | /api/admin/device-sync/connections/{id}/token     | `{}`                         |
| POST   | /api/admin/device-sync/connections/{id}/revoke    | `{}`                         |

Creating a connection or regenerating its token answers with the token, the user id, the
PulsHealth pairing code and its QR image: the only time the token is shown (only its SHA-256 is
stored). Those answers are never cached. Connections are never deleted (revoke instead).
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...device_sync import admin
from ..authorization import SUBJECT_PATTERN, Caller, current_caller, require
from ..errors import ApiError

router = APIRouter(prefix="/api/admin/device-sync", dependencies=[require("admin")], tags=["admin-device-sync"])

ConnectionId = Path(..., ge=1, le=9223372036854775807)

_MESSAGES = {
    "invalid_settings": 400,
    "settings_missing": 409,
    "connection_not_found": 404,
    "invalid_connection": 400,
}


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SettingsChange(_Body):
    public_url: str = Field(min_length=8, max_length=300)
    tier: Literal["free", "full"]


class ConnectionCreate(_Body):
    subject_key: str = Field(min_length=1, max_length=63, pattern=SUBJECT_PATTERN)
    label: str = Field(min_length=1, max_length=100)


class Empty(_Body):
    pass


def _run(request: Request, login: str, action):
    try:
        with request.app.state.database.connection(login) as conn:
            return action(conn)
    except admin.DeviceSyncError as exc:
        raise ApiError(_MESSAGES[exc.code], exc.code, str(exc)) from None


def _secret_answer(result: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(jsonable_encoder(result), status_code=status,
                        headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.get("")
def overview(request: Request):
    """``{settings, tiers, connections}``: settings is null until saved; tiers lists the types
    each tier's pairing code asks for; connections carry batch counts (never tokens)."""
    def read(conn):
        return {"settings": admin.get_settings(conn),
                "tiers": {name: list(types) for name, types in admin.TIER_TYPES.items()},
                "connections": admin.list_connections(conn)}
    return _run(request, "web_read", read)


@router.put("/settings")
def save_settings(body: SettingsChange, request: Request, caller: Caller = Depends(current_caller)):
    """Save the base URL phones upload to and the tier; existing pairing codes keep the URL
    they were made with."""
    return _run(request, "web_write", lambda conn: admin.save_settings(conn, body.public_url, body.tier,
                                                                       caller.identity.key))


@router.post("/connections")
def create_connection(body: ConnectionCreate, request: Request, caller: Caller = Depends(current_caller)):
    """A new connection (201) with its token, user id, pairing code and QR image, shown once."""
    result = _run(request, "web_write", lambda conn: admin.create_connection(conn, body.subject_key, body.label,
                                                                             caller.identity.key))
    return _secret_answer(result, 201)


@router.get("/connections/{connection_id}/types")
def connection_types(request: Request, connection_id: int = ConnectionId):
    """``{"types": {identifier: samples}}`` received so far."""
    return {"types": _run(request, "web_read", lambda conn: admin.type_counts(conn, connection_id))}


@router.post("/connections/{connection_id}/token")
def regenerate_token(request: Request, body: Empty | None = None, connection_id: int = ConnectionId,
                     caller: Caller = Depends(current_caller)):
    """A new token for an active connection, shown once; the old token stops working."""
    result = _run(request, "web_write", lambda conn: admin.regenerate_token(conn, connection_id, caller.identity.key))
    return _secret_answer(result)


@router.post("/connections/{connection_id}/revoke")
def revoke(request: Request, body: Empty | None = None, connection_id: int = ConnectionId,
           caller: Caller = Depends(current_caller)):
    """Revoke a connection: its phone is refused from now on; received batches stay."""
    return _run(request, "web_write", lambda conn: admin.revoke_connection(conn, connection_id, caller.identity.key))
