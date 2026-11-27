"""Administration of web principals (``access.principals``) and subjects.

All changes go through the baseline's SECURITY DEFINER functions, which validate the
values, take the advisory lock and write the audit row:

| Change                         | Function                                  | Audit                      |
|--------------------------------|-------------------------------------------|----------------------------|
| grant a Google account         | ``access.create_principal``               | ``access.principal_events`` |
| change role / subject / enable | ``access.update_principal``               | ``access.principal_events`` |
| create a subject               | ``health.create_subject``                 | ``created_by``/``updated_by`` |
| rename / change time zone      | ``health.update_subject``                 | ``updated_by``             |
| make a subject the default     | ``health.set_default_subject``            | ``updated_by``             |

Principal rows are never deleted (disable instead). The local administrator is not
stored. Lists read with ``health_web_read``; changes and the principal audit use
``health_web_write`` (the only web login that may read ``access.principal_events``).
"""

from __future__ import annotations

import psycopg

PRINCIPAL_COLUMNS = "id, auth_method, identity, role, subject_key, enabled, created_at, created_by, updated_at, updated_by"
SUBJECT_COLUMNS = "subject_key, display_name, is_default, home_timezone, created_at, created_by, updated_at, updated_by"
EVENT_PAGE_DEFAULT = 50
EVENT_PAGE_MAX = 200


class AccessError(Exception):
    code = "access_error"


class PrincipalNotFound(AccessError):
    code = "principal_not_found"


class PrincipalExists(AccessError):
    code = "principal_exists"


class InvalidPrincipal(AccessError):
    code = "invalid_principal"


class SubjectNotFound(AccessError):
    code = "subject_not_found"


class SubjectExists(AccessError):
    code = "subject_exists"


class InvalidSubject(AccessError):
    code = "invalid_subject"


# ---- Principals -----------------------------------------------------------------------------

def list_principals(conn: psycopg.Connection, include_disabled: bool = True) -> list[dict]:
    query = f"SELECT {PRINCIPAL_COLUMNS} FROM access.principals"
    if not include_disabled:
        query += " WHERE enabled"
    return conn.execute(query + " ORDER BY identity, id").fetchall()


def get_principal(conn: psycopg.Connection, principal_id: int) -> dict:
    row = conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.principals WHERE id = %s", (principal_id,)).fetchone()
    if row is None:
        raise PrincipalNotFound("principal not found")
    return row


def find_principal(conn: psycopg.Connection, email: str) -> dict | None:
    return conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.principals "
                        "WHERE auth_method = 'google' AND identity = lower(btrim(%s))", (email,)).fetchone()


def _subject_exists(conn, subject_key: str) -> bool:
    return conn.execute("SELECT 1 FROM health.subjects WHERE subject_key = %s", (subject_key,)).fetchone() is not None


def _check_role_subject(conn, role: str, subject_key: str | None) -> None:
    if (role == "admin") != (subject_key is None):
        raise InvalidPrincipal("admin has no subject; user and reader need one")
    if subject_key is not None and not _subject_exists(conn, subject_key):
        raise SubjectNotFound("subject not found")


def create_principal(conn: psycopg.Connection, email: str, role: str, subject_key: str | None, actor: str,
                     auth_method: str = "google") -> dict:
    _check_role_subject(conn, role, subject_key)
    if find_principal(conn, email) is not None:
        raise PrincipalExists("a principal with this identity exists")
    try:
        return conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.create_principal(%s, %s, %s, %s, %s)",
                            (auth_method, email, role, subject_key, actor)).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate == "23505":
            raise PrincipalExists("a principal with this identity exists") from None
        if exc.sqlstate == "22023":
            raise InvalidPrincipal("the principal is not valid") from None
        raise


def update_principal(conn: psycopg.Connection, principal_id: int, role: str, subject_key: str | None,
                     enabled: bool, actor: str) -> dict:
    get_principal(conn, principal_id)
    _check_role_subject(conn, role, subject_key)
    try:
        return conn.execute(f"SELECT {PRINCIPAL_COLUMNS} FROM access.update_principal(%s, %s, %s, %s, %s)",
                            (principal_id, role, subject_key, enabled, actor)).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate == "22023":
            raise InvalidPrincipal("the principal change is not valid") from None
        raise


def principal_events(conn: psycopg.Connection, principal_id: int | None = None, before: int | None = None,
                     limit: int = EVENT_PAGE_DEFAULT) -> dict:
    """Audit rows newest first, optionally for one principal; ``next_cursor`` pages."""
    if not 1 <= limit <= EVENT_PAGE_MAX:
        raise ValueError("limit out of range")
    if principal_id is not None:
        get_principal(conn, principal_id)
    rows = conn.execute(
        "SELECT e.id, e.principal_id, p.auth_method, p.identity, e.event, e.role, e.subject_key, e.enabled, "
        "       e.actor, e.created_at "
        "  FROM access.principal_events e JOIN access.principals p ON p.id = e.principal_id "
        " WHERE (%(principal)s::bigint IS NULL OR e.principal_id = %(principal)s::bigint) "
        "   AND (%(before)s::bigint IS NULL OR e.id < %(before)s::bigint) "
        " ORDER BY e.id DESC LIMIT %(limit)s",
        {"principal": principal_id, "before": before, "limit": limit + 1}).fetchall()
    items = rows[:limit]
    return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}


# ---- Subjects -------------------------------------------------------------------------------

def get_subject(conn: psycopg.Connection, subject_key: str) -> dict:
    row = conn.execute(f"SELECT {SUBJECT_COLUMNS} FROM health.subjects WHERE subject_key = %s",
                       (subject_key,)).fetchone()
    if row is None:
        raise SubjectNotFound("subject not found")
    return row


def _subject_call(conn, function: str, *params) -> dict:
    placeholders = ", ".join(["%s"] * len(params))
    try:
        return conn.execute(f"SELECT {SUBJECT_COLUMNS} FROM health.{function}({placeholders})", params).fetchone()
    except psycopg.Error as exc:
        if exc.sqlstate == "23505":
            raise SubjectExists("a subject with this key exists") from None
        if exc.sqlstate == "22023":
            raise InvalidSubject("the subject values are not valid") from None
        raise


def create_subject(conn: psycopg.Connection, subject_key: str, display_name: str, home_timezone: str | None,
                   actor: str) -> dict:
    if _subject_exists(conn, subject_key):
        raise SubjectExists("a subject with this key exists")
    return _subject_call(conn, "create_subject", subject_key, display_name, home_timezone, actor)


def update_subject(conn: psycopg.Connection, subject_key: str, display_name: str | None,
                   home_timezone: str | None, actor: str) -> dict:
    get_subject(conn, subject_key)
    return _subject_call(conn, "update_subject", subject_key, display_name, home_timezone, actor)


def set_default_subject(conn: psycopg.Connection, subject_key: str, actor: str) -> dict:
    get_subject(conn, subject_key)
    return _subject_call(conn, "set_default_subject", subject_key, actor)
