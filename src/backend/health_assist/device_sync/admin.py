"""Admin side of device sync: settings, connections, tokens and the pairing code.

Changes go through the SECURITY DEFINER functions of 014_device_sync (``health_web_write``),
reads use ``health_web_read`` (which cannot see token hashes or batch bodies).

A token is 43 URL-safe characters (256 bits) made here; only its SHA-256 and its last four
characters are stored, so it is shown once: in the answer that creates the connection or
regenerates its token. The same answer carries the PulsHealth pairing code
``puls://pair?url=…&token=…&user=…&types=…`` and that code as a QR image (SVG markup), which
the app's Scan Pairing Code reads.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import re
import secrets
import uuid
from urllib.parse import quote, urlsplit

import psycopg
import segno

# A paired phone without an upload for this long is reported (Overview, Admin › Operations).
QUIET_DAYS = 2

# Raw-sample types the pairing code asks for, per tier (HealthKit identifiers). The tier limits
# nothing else: the app decides what it sends, and every valid batch is stored.
FREE_TYPES = (
    "HKQuantityTypeIdentifierHeartRate",
    "HKCategoryTypeIdentifierSleepAnalysis",
    "HKQuantityTypeIdentifierBodyMass",
    "HKQuantityTypeIdentifierStepCount",
    "HKQuantityTypeIdentifierActiveEnergyBurned",
)
FULL_TYPES = FREE_TYPES + (
    "HKQuantityTypeIdentifierRestingHeartRate",
    "HKQuantityTypeIdentifierOxygenSaturation",
    "HKQuantityTypeIdentifierBloodPressureSystolic",
    "HKQuantityTypeIdentifierBloodPressureDiastolic",
    "HKQuantityTypeIdentifierBodyFatPercentage",
    "HKQuantityTypeIdentifierWaistCircumference",
    "HKWorkoutTypeIdentifier",
)
TIER_TYPES = {"free": FREE_TYPES, "full": FULL_TYPES}

CONNECTION_COLUMNS = ("id, subject_key, label, app, user_id, token_hint, token_created_at, created_by, created_at, "
                      "revoked_by, revoked_at, last_seen_at")


class DeviceSyncError(Exception):
    code = "device_sync_error"


class InvalidSettings(DeviceSyncError):
    code = "invalid_settings"


class SettingsMissing(DeviceSyncError):
    code = "settings_missing"


class ConnectionNotFound(DeviceSyncError):
    code = "connection_not_found"


class InvalidConnection(DeviceSyncError):
    code = "invalid_connection"


# ---- Values ---------------------------------------------------------------------------------------

def _local_host(host: str) -> bool:
    """Hosts the app reaches over plain http: localhost, *.local, private IPv4 ranges."""
    name = host.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost") or name.endswith(".local"):
        return True
    try:
        address = ipaddress.IPv4Address(name)
    except ValueError:
        return False
    return any(address in ipaddress.IPv4Network(net)
               for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))


def normalize_public_url(value: str) -> str:
    """The base URL phones upload to, as the app accepts it: https, or http only for a local-
    network host; no query or fragment; no trailing slash; at most 300 characters."""
    value = (value or "").strip().rstrip("/")
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        raise InvalidSettings("The URL is not valid.") from None
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.query or parts.fragment \
            or parts.username or parts.password or not re.fullmatch(r"[^\s]{8,300}", value):
        raise InvalidSettings("Use an https:// URL without query, for example https://host.example.ts.net:8445.")
    if parts.scheme == "http" and not _local_host(parts.hostname):
        raise InvalidSettings("PulsHealth accepts http:// only for local-network hosts; use https://.")
    return value


def new_token() -> tuple[str, str, str]:
    """(token, sha256 hex, hint): 43 URL-safe characters, never stored in clear."""
    token = secrets.token_urlsafe(32)
    return token, token_sha256(token), token[-4:]


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def pairing_code(public_url: str, token: str, user_id: str, tier: str) -> str:
    """The PulsHealth pairing (setup) link; every value percent-encoded."""
    items = (("url", public_url), ("token", token), ("user", user_id), ("types", ",".join(TIER_TYPES[tier])))
    return "puls://pair?" + "&".join(f"{name}={quote(value, safe='')}" for name, value in items)


def qr_svg(text: str) -> str:
    """A standalone SVG document of the QR code of ``text`` (no script). The page shows it as an
    <img> through a blob: URL, which the Content-Security-Policy allows (data: is not)."""
    out = io.BytesIO()
    segno.make_qr(text, error="m").save(out, kind="svg", scale=6, border=2, light="#fff", xmldecl=False, svgclass=None,
                                        lineclass=None)
    return out.getvalue().decode("utf-8")


# ---- Reads (health_web_read) ----------------------------------------------------------------------

def get_settings(conn: psycopg.Connection) -> dict | None:
    return conn.execute("SELECT public_url, tier, updated_at, updated_by FROM device_sync.settings").fetchone()


def list_connections(conn: psycopg.Connection) -> list[dict]:
    """Every connection (active first, newest first) with its batch statistics."""
    rows = conn.execute(
        f"SELECT {', '.join('c.' + c.strip() for c in CONNECTION_COLUMNS.split(','))}, "
        "       coalesce(b.batches, 0) AS batches, b.last_batch_at, coalesce(b.samples, 0) AS samples, "
        "       coalesce(b.imported, 0) AS imported, coalesce(b.failed, 0) AS failed "
        "  FROM device_sync.connections c "
        "  LEFT JOIN (SELECT x.connection_id, count(*) AS batches, max(x.received_at) AS last_batch_at, "
        "                    sum((x.line_counts->>'sampleCount')::bigint) AS samples, "
        "                    count(*) FILTER (WHERE i.status = 'imported') AS imported, "
        "                    count(*) FILTER (WHERE i.status = 'failed') AS failed "
        "               FROM device_sync.batches x LEFT JOIN device_sync.batch_imports i ON i.batch_pk = x.id "
        "              GROUP BY x.connection_id) b ON b.connection_id = c.id "
        " ORDER BY c.revoked_at IS NOT NULL, c.created_at DESC, c.id DESC").fetchall()
    return rows


def phones(conn: psycopg.Connection, subject: str | None = None) -> list[dict]:
    """The paired (not revoked) phones, of one subject or all: label, subject, last upload with
    data, and ``quiet`` when there was none for QUIET_DAYS (counted from the pairing before the
    first upload). A connection test is not an upload."""
    return conn.execute(
        """SELECT c.label, c.subject_key, c.created_at, b.last_upload_at,
                  coalesce(b.last_upload_at, c.created_at) < now() - %s * interval '1 day' AS quiet
             FROM device_sync.connections c
             LEFT JOIN LATERAL (SELECT max(x.received_at) AS last_upload_at FROM device_sync.batches x
                                 WHERE x.connection_id = c.id) b ON true
            WHERE c.revoked_at IS NULL AND (%s::text IS NULL OR c.subject_key = %s)
            ORDER BY c.label, c.id""", (QUIET_DAYS, subject, subject)).fetchall()


def type_counts(conn: psycopg.Connection, connection_id: int) -> dict[str, int]:
    """Samples received per type for one connection (sum over its batches)."""
    rows = conn.execute(
        "SELECT t.key AS type, sum(t.value::bigint) AS samples FROM device_sync.batches b, "
        "       jsonb_each_text(b.type_counts) t WHERE b.connection_id = %s GROUP BY t.key ORDER BY t.key",
        (connection_id,)).fetchall()
    return {row["type"]: int(row["samples"]) for row in rows}


# ---- Changes (health_web_write) -------------------------------------------------------------------

def _public(row: dict) -> dict:
    return {key: row[key] for key in (c.strip() for c in CONNECTION_COLUMNS.split(","))}


def save_settings(conn: psycopg.Connection, public_url: str, tier: str, actor: str) -> dict:
    if tier not in TIER_TYPES:
        raise InvalidSettings("The tier is free or full.")
    url = normalize_public_url(public_url)
    row = conn.execute("SELECT public_url, tier, updated_at, updated_by FROM device_sync.set_settings(%s, %s, %s)",
                       (url, tier, actor)).fetchone()
    return row


def _pairing(conn: psycopg.Connection, row: dict, token: str) -> dict:
    settings = get_settings(conn)
    if settings is None:
        raise SettingsMissing("Save the public URL first.")
    code = pairing_code(settings["public_url"], token, str(row["user_id"]), settings["tier"])
    return {"connection": _public(row), "token": token, "user_id": str(row["user_id"]),
            "public_url": settings["public_url"], "tier": settings["tier"], "pairing_code": code,
            "qr_svg": qr_svg(code)}


def create_connection(conn: psycopg.Connection, subject_key: str, label: str, actor: str) -> dict:
    """A new connection with a fresh user id and token; the answer is the only place the token
    appears."""
    if get_settings(conn) is None:
        raise SettingsMissing("Save the public URL first.")
    label = (label or "").strip()
    if not 1 <= len(label) <= 100:
        raise InvalidConnection("The label is 1-100 characters.")
    if conn.execute("SELECT 1 FROM health.subjects WHERE subject_key = %s", (subject_key,)).fetchone() is None:
        raise InvalidConnection("No such subject.")
    token, digest, hint = new_token()
    row = conn.execute("SELECT * FROM device_sync.create_connection(%s, %s, %s, %s, %s, %s)",
                       (subject_key, label, uuid.uuid4(), digest, hint, actor)).fetchone()
    return _pairing(conn, row, token)


def regenerate_token(conn: psycopg.Connection, connection_id: int, actor: str) -> dict:
    """A new token for an active connection (same user id); the old token stops at once."""
    if get_settings(conn) is None:
        raise SettingsMissing("Save the public URL first.")
    token, digest, hint = new_token()
    try:
        row = conn.execute("SELECT * FROM device_sync.regenerate_token(%s, %s, %s, %s)",
                           (connection_id, digest, hint, actor)).fetchone()
    except psycopg.errors.InvalidParameterValue:
        raise ConnectionNotFound("No such active connection.") from None
    return _pairing(conn, row, token)


def revoke_connection(conn: psycopg.Connection, connection_id: int, actor: str) -> dict:
    try:
        row = conn.execute("SELECT * FROM device_sync.revoke_connection(%s, %s)", (connection_id, actor)).fetchone()
    except psycopg.errors.InvalidParameterValue:
        raise ConnectionNotFound("No such active connection.") from None
    return _public(row)
