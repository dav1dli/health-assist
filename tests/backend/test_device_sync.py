"""Device sync: Puls Sync Protocol parsing, pairing values, the ingest service and the admin API.

Unit tests need nothing; the database tests run against the throwaway database
(tests/backend/run_backend_tests.sh). All tokens, ids and values are synthetic.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import uuid
from urllib.parse import parse_qsl, urlsplit

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, local_headers,
                      make_base_env, make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient

from health_assist.config import Settings
from health_assist.device_sync import admin, ingest, protocol
from health_assist.web import create_app

USER = "0b0e0a0d-0000-4000-8000-00000000c0de"
TOKEN = "synthetic-token-" + "x" * 27


def sample(n: int = 0, type_: str = "HKQuantityTypeIdentifierHeartRate") -> dict:
    return {"kind": "quantity", "uuid": str(uuid.UUID(int=n + 1)), "type": type_, "start": 1.7e9 + n,
            "end": 1.7e9 + n, "value": 60 + n, "unit": "count/min"}


def body(samples=(), deleted=(), batch_id: str | None = None, **header) -> bytes:
    head = {"schemaVersion": 1, "batchID": batch_id or str(uuid.uuid4()), "deviceID": "device-1", "type": "samples",
            "reason": "incremental", "exportedAt": 1.7e9, "clientVersion": "1.0 (1)",
            "sampleCount": len(samples), "deletionCount": len(deleted), **header}
    lines = [head, *samples, *({"deleted": d} for d in deleted)]
    return "\n".join(json.dumps(line) for line in lines).encode() + b"\n"


# ---- Protocol ------------------------------------------------------------------------------------

def test_parse_batch_counts_types_and_keeps_no_values():
    batch = protocol.parse_batch(body([sample(0), sample(1), sample(2, "HKQuantityTypeIdentifierStepCount")],
                                      [{"uuid": str(uuid.uuid4()), "type": "HKQuantityTypeIdentifierHeartRate"}]))
    assert batch.type_counts == {"HKQuantityTypeIdentifierHeartRate": 2, "HKQuantityTypeIdentifierStepCount": 1}
    assert batch.line_counts["sampleCount"] == 3 and batch.line_counts["deletionCount"] == 1
    assert batch.reason == "incremental" and batch.client_version == "1.0 (1)" and not batch.empty
    assert set(batch.__dict__) == {"batch_id", "reason", "client_version", "line_counts", "type_counts"}


def test_probe_is_empty():
    assert protocol.parse_batch(body(type="probe")).empty


@pytest.mark.parametrize("data, message", [
    (b"", "empty batch"),
    (b"{nope", "header: bad JSON"),
    (body([sample()], sampleCount=2), "fewer lines"),
    (body([sample()], sampleCount=0), "more lines"),
    (body([{**sample(), "kind": "weird"}]), "invalid kind"),
    (body([{**sample(), "uuid": "x"}]), "malformed UUID"),
    (body(reason="sometimes"), "bad reason"),
    (body(sampleCount=-1), "bad sampleCount"),
    (body([{"deleted": {"uuid": str(uuid.uuid4()), "type": "t"}}]), "misplaced wrapper 'deleted'"),
    (body([{**sample(), "deleted": {}}]), "wrapper key in a sample slot"),
])
def test_parse_batch_refuses_malformed(data, message):
    with pytest.raises(protocol.Refused) as exc:
        protocol.parse_batch(data)
    assert exc.value.status == 400 and message in exc.value.body["error"]


def test_unsupported_version_has_the_fixed_body():
    for value in ("2", 2, True):
        with pytest.raises(protocol.Refused) as exc:
            protocol.check_version(value)
        assert exc.value.body == {"error": "unsupported protocol version", "supportedVersions": [1]}
    with pytest.raises(protocol.Refused):
        protocol.parse_batch(body(schemaVersion=2))
    for value in (None, "1", 1):
        protocol.check_version(value)


def test_decode_body():
    data = body([sample()])
    assert protocol.decode_body(gzip.compress(data), "gzip") == data
    assert protocol.decode_body(data, None) == data
    for raw, encoding in ((data, "gzip"), (gzip.compress(data)[:-10], "gzip"), (data, "br")):
        with pytest.raises(protocol.Refused) as exc:
            protocol.decode_body(raw, encoding)
        assert exc.value.status == 400


def test_decode_body_caps_the_decoded_size(monkeypatch):
    monkeypatch.setattr(protocol, "MAX_DECODED", 1000)
    with pytest.raises(protocol.Refused) as exc:
        protocol.decode_body(gzip.compress(b"a" * 5000), "gzip")
    assert exc.value.status == 413


# ---- Admin values --------------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("https://host.example.ts.net:8445/", "https://host.example.ts.net:8445"),
    (" https://host.example.ts.net:8445 ", "https://host.example.ts.net:8445"),
    ("http://192.168.1.20:8445", "http://192.168.1.20:8445"),
    ("http://nas.local:8445", "http://nas.local:8445"),
])
def test_public_url_accepted(value, expected):
    assert admin.normalize_public_url(value) == expected


@pytest.mark.parametrize("value", ["http://100.64.0.1:8445", "http://host.example.com", "ftp://host.example",
                                   "https://host.example?x=1", "https://user:pw@host.example", "https://",
                                   "https://host.example:99999", "host.example"])
def test_public_url_refused(value):
    with pytest.raises(admin.InvalidSettings):
        admin.normalize_public_url(value)


def test_new_token_is_hashed_and_hinted():
    token, digest, hint = admin.new_token()
    assert len(token) == 43 and ingest.TOKEN_SHAPE.match(token)
    assert digest == admin.token_sha256(token) and len(digest) == 64 and hint == token[-4:]
    assert admin.new_token()[0] != token


def test_pairing_code_round_trips_through_percent_encoding():
    code = admin.pairing_code("https://host.example.ts.net:8445", "a+b/c=d", USER, "free")
    parts = urlsplit(code)
    assert (parts.scheme, parts.netloc, parts.path) == ("puls", "pair", "")
    values = dict(parse_qsl(parts.query))
    assert values == {"url": "https://host.example.ts.net:8445", "token": "a+b/c=d", "user": USER,
                      "types": ",".join(admin.FREE_TYPES)}
    assert "a+b" not in code and len(admin.FREE_TYPES) == 5
    assert set(admin.FREE_TYPES) < set(admin.FULL_TYPES)


def test_qr_is_a_standalone_svg_without_script():
    svg = admin.qr_svg(admin.pairing_code("https://host.example.ts.net:8445", TOKEN, USER, "full"))
    assert svg.startswith("<svg") and 'xmlns="http://www.w3.org/2000/svg"' in svg
    assert "script" not in svg.lower() and "href" not in svg.lower()


# ---- Ingest service with a fake store ------------------------------------------------------------

class FakeStore:
    def __init__(self, fail: Exception | None = None):
        self.batches: dict[str, dict] = {}
        self.fail = fail

    def authenticate(self, digest, user_id):
        if self.fail:
            raise self.fail
        if digest != admin.token_sha256(TOKEN):
            return "unauthorized"
        return "ok" if user_id == USER else "wrong_user"

    def store(self, digest, user_id, batch, trigger, body_gzip, body_sha256, body_bytes):
        status = self.authenticate(digest, user_id)
        if status != "ok":
            return status
        if batch.batch_id in self.batches:
            return "replay"
        self.batches[batch.batch_id] = {"batch": batch, "trigger": trigger, "gzip": body_gzip, "bytes": body_bytes}
        return "stored"


def headers(token: str = TOKEN, user: str | None = USER, **extra) -> dict:
    result = {"Authorization": f"Bearer {token}", "X-Puls-Protocol": "1", "Content-Encoding": "gzip",
              "Content-Type": "application/x-ndjson", **extra}
    if user is not None:
        result["X-User-ID"] = user
    return result


@pytest.fixture
def fake():
    store = FakeStore()
    with TestClient(ingest.create_app(store=store)) as client:
        client.store = store
        yield client


def test_healthz_needs_no_token(fake):
    assert fake.get("/healthz").json() == {"ok": True}


def test_capabilities_needs_the_token(fake):
    assert fake.get("/v1/capabilities", headers=headers()).json()["protocolVersions"] == [1]
    assert fake.get("/v1/capabilities", headers=headers(token="wrong-token-" + "y" * 20)).status_code == 401
    assert fake.get("/v1/capabilities").status_code == 401
    assert fake.get("/v1/capabilities", headers=headers(user=str(uuid.uuid4()))).status_code == 403
    response = fake.get("/v1/capabilities", headers=headers(**{"X-Puls-Protocol": "2"}))
    assert response.status_code == 400 and response.json()["supportedVersions"] == [1]


def test_batch_is_stored_once_and_replay_is_ok(fake):
    data = gzip.compress(body([sample(0), sample(1)]))
    first = fake.post("/v1/batches", content=data, headers=headers(**{"X-Wake-Trigger": "observer"}))
    again = fake.post("/v1/batches", content=data, headers=headers())
    assert (first.status_code, again.status_code) == (200, 200)
    (stored,) = fake.store.batches.values()
    assert stored["gzip"] == data and stored["trigger"] == "observer"
    assert stored["batch"].type_counts == {"HKQuantityTypeIdentifierHeartRate": 2}
    assert first.headers["cache-control"] == "no-store"


def test_plain_body_is_stored_gzipped(fake):
    data = body([sample()])
    assert fake.post("/v1/batches", content=data, headers={**headers(), "Content-Encoding": "identity"}).status_code == 200
    (stored,) = fake.store.batches.values()
    assert gzip.decompress(stored["gzip"]) == data and stored["bytes"] == len(data)


def test_probe_is_answered_and_not_stored(fake):
    assert fake.post("/v1/batches", content=gzip.compress(body(type="probe")), headers=headers()).status_code == 200
    assert fake.store.batches == {}


def route_body(samples=(), series=True) -> bytes:
    """A batch in the protocol's line order: samples, a route, a heart-rate series."""
    workout = str(uuid.UUID(int=99))
    route = {"route": {"workoutUUID": workout, "points": [{"t": 1.7e12, "lat": 12.3456, "lon": 65.4321}]}}
    points = {"series": {"workoutUUID": workout, "type": "HKQuantityTypeIdentifierHeartRate",
                         "points": [{"t": 1.7e12, "value": 120.0}]}}
    lines = [route, *([points] if series else [])]
    return body(samples, routeCount=1, seriesCount=int(series)) + b"".join(json.dumps(x).encode() + b"\n" for x in lines)


def test_gps_routes_are_never_stored(fake):
    sent = route_body([sample()])
    decoded, batch = protocol.without_routes(sent, protocol.parse_batch(sent))
    assert batch.line_counts["routeCount"] == 0
    assert (batch.line_counts["sampleCount"], batch.line_counts["seriesCount"]) == (1, 1)
    assert decoded.splitlines()[1:] == [sent.splitlines()[1], sent.splitlines()[3]]  # the other lines as sent
    assert b"12.3456" in sent and b"12.3456" not in decoded and b"route\"" not in decoded

    _, stored, digest, size = ingest._prepare(gzip.compress(sent), "gzip")
    assert gzip.decompress(stored) == decoded and digest == hashlib.sha256(decoded).hexdigest() and size == len(decoded)
    assert ingest._prepare(gzip.compress(route_body(series=False)), "gzip")[0].empty  # only a route: not stored
    untouched = gzip.compress(body([sample()]))
    assert ingest._prepare(untouched, "gzip")[1] is untouched


def test_refusals(fake):
    good = gzip.compress(body([sample()]))
    assert fake.post("/v1/batches", content=good, headers=headers(token="short")).status_code == 401
    assert fake.post("/v1/batches", content=good, headers=headers(user=str(uuid.uuid4()))).status_code == 403
    assert fake.post("/v1/batches", content=good, headers=headers(user="not-a-uuid")).status_code == 400
    assert fake.post("/v1/batches", content=good, headers=headers(**{"X-Wake-ID": "nope"})).status_code == 400
    assert fake.post("/v1/batches", content=b"not gzip", headers=headers()).status_code == 400
    assert fake.get("/v1/batches", headers=headers()).status_code == 405
    assert fake.get("/elsewhere").status_code == 404
    assert fake.store.batches == {}


def test_token_is_checked_before_the_body(fake):
    response = fake.post("/v1/batches", content=b"garbage", headers=headers(token="wrong-token-" + "y" * 20))
    assert response.status_code == 401


def test_oversized_body_is_413(fake, monkeypatch):
    monkeypatch.setattr(protocol, "MAX_BODY", 100)
    response = fake.post("/v1/batches", content=b"x" * 200, headers=headers())
    assert response.status_code == 413 and response.headers["connection"] == "close"


def test_storage_failure_is_transient():
    with TestClient(ingest.create_app(store=FakeStore(fail=RuntimeError("down")))) as client:
        response = client.post("/v1/batches", content=gzip.compress(body([sample()])), headers=headers())
    assert response.status_code == 503


def test_unconfigured_user_header_means_the_default_user(fake):
    # The app may omit X-User-ID; it is then the protocol's default, which is not this connection's.
    assert fake.post("/v1/batches", content=gzip.compress(body([sample()])),
                     headers=headers(user=None)).status_code == 403


# ---- Database: admin API, real ingest and archive import -----------------------------------------

db = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOCAL = local_headers()
ADMIN = google_headers("admin@example.com")
MEMBER = google_headers("user@example.com")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("devsync") / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        superuser_query(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex")):
            superuser_query(environment, "SELECT access.create_principal('google', %s, %s, %s, 'test')",
                            (email, role, subject))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def web(env):
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture(scope="module")
def device(env):
    with TestClient(ingest.create_app(Settings.from_env(env))) as client:
        yield client


API = "/api/admin/device-sync"


def pair(web, label="iPhone"):
    response = web.post(f"{API}/connections", json={"subject_key": "alex", "label": label}, headers=LOCAL)
    assert response.status_code == 201, response.text
    return response


@db
def test_admin_flow_and_real_ingest(env, web, device):
    assert web.get(API, headers=MEMBER).status_code == 403
    overview = web.get(API, headers=ADMIN).json()
    assert overview["settings"] is None and overview["tiers"]["free"] == list(admin.FREE_TYPES)
    assert web.post(f"{API}/connections", json={"subject_key": "alex", "label": "x"},
                    headers=LOCAL).status_code == 409
    assert web.put(f"{API}/settings", json={"public_url": "http://host.example.com", "tier": "free"},
                   headers=LOCAL).status_code == 400
    saved = web.put(f"{API}/settings", json={"public_url": "https://host.example.ts.net:8445/", "tier": "free"},
                    headers=LOCAL)
    assert saved.status_code == 200 and saved.json()["public_url"] == "https://host.example.ts.net:8445"
    assert web.post(f"{API}/connections", json={"subject_key": "nobody", "label": "x"},
                    headers=LOCAL).status_code == 400

    response = pair(web)
    assert response.headers["cache-control"] == "no-store"
    paired = response.json()
    token, user, conn_id = paired["token"], paired["user_id"], paired["connection"]["id"]
    values = dict(parse_qsl(urlsplit(paired["pairing_code"]).query))
    assert values["token"] == token and values["user"] == user and values["url"] == "https://host.example.ts.net:8445"
    assert paired["qr_svg"].startswith("<svg")
    # Only the hash is stored; the overview never carries a token or its hash.
    stored = superuser_query(env, "SELECT token_sha256 FROM device_sync.connections WHERE id = %s", (conn_id,))
    assert stored[0][0] == admin.token_sha256(token)
    listing = web.get(API, headers=LOCAL).text
    assert token not in listing and admin.token_sha256(token) not in listing

    auth = {"Authorization": f"Bearer {token}", "X-User-ID": user, "X-Puls-Protocol": "1",
            "Content-Encoding": "gzip"}
    assert device.get("/v1/capabilities", headers=auth).status_code == 200
    data = gzip.compress(body([sample(0), sample(1, "HKQuantityTypeIdentifierStepCount")]))
    assert device.post("/v1/batches", content=data, headers=auth).status_code == 200
    assert device.post("/v1/batches", content=data, headers=auth).status_code == 200
    assert device.post("/v1/batches", content=data, headers={**auth, "X-User-ID": str(uuid.uuid4())}).status_code == 403
    rows = superuser_query(env, "SELECT body_gzip, subject_key FROM device_sync.batches WHERE connection_id = %s",
                           (conn_id,))
    assert len(rows) == 1 and bytes(rows[0][0]) == data and rows[0][1] == "alex"

    (listed,) = [c for c in web.get(API, headers=LOCAL).json()["connections"] if c["id"] == conn_id]
    assert listed["batches"] == 1 and listed["samples"] == 2 and listed["last_seen_at"]
    types = web.get(f"{API}/connections/{conn_id}/types", headers=LOCAL).json()["types"]
    assert types == {"HKQuantityTypeIdentifierHeartRate": 1, "HKQuantityTypeIdentifierStepCount": 1}

    renewed = web.post(f"{API}/connections/{conn_id}/token", json={}, headers=LOCAL).json()
    assert renewed["user_id"] == user and renewed["token"] != token
    assert device.get("/v1/capabilities", headers=auth).status_code == 401
    auth["Authorization"] = f"Bearer {renewed['token']}"
    assert device.get("/v1/capabilities", headers=auth).status_code == 200

    assert web.post(f"{API}/connections/{conn_id}/revoke", json={}, headers=LOCAL).status_code == 200
    assert device.get("/v1/capabilities", headers=auth).status_code == 401
    assert web.post(f"{API}/connections/{conn_id}/revoke", json={}, headers=LOCAL).status_code == 404
    assert web.post(f"{API}/connections/{conn_id}/token", json={}, headers=LOCAL).status_code == 404
    assert web.post(f"{API}/connections/999999/revoke", json={}, headers=LOCAL).status_code == 404


@db
def test_a_phone_without_uploads_for_two_days_is_reported(env, web):
    superuser_query(env, "UPDATE device_sync.connections SET revoked_at = now(), revoked_by = 'test' "
                         "WHERE revoked_at IS NULL RETURNING id")
    phone = pair(web, "Quiet phone").json()["connection"]["id"]

    def reported(**query):
        overview = web.get("/api/overview", params={"subject": "alex", **query}, headers=LOCAL).json()["quiet_phones"]
        status = web.get("/api/admin/system-status", headers=LOCAL).json()["phones"]
        assert [p["label"] for p in status] == ["Quiet phone"] and status[0]["quiet"] is bool(overview)
        return overview

    def age(table, column, hours):
        key = "id" if table == "connections" else "connection_id"
        superuser_query(env, f"UPDATE device_sync.{table} SET {column} = now() - %s * interval '1 hour' WHERE {key} = %s "
                             "RETURNING 1", (hours, phone))

    assert reported() == []                                   # just paired
    age("connections", "created_at", 49)
    assert reported() == [{"label": "Quiet phone", "last_upload_at": None}]  # never uploaded
    superuser_query(env, """INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, reason, line_counts,
                                type_counts, body_gzip, body_sha256, body_bytes)
                            VALUES (%s, 'alex', %s, 'incremental', '{}', '{}', 'x', %s, 1) RETURNING id""",
                    (phone, uuid.uuid4(), "a" * 64))
    age("batches", "received_at", 47)
    assert reported() == []
    age("batches", "received_at", 49)
    assert reported()[0]["last_upload_at"]
    other = web.get("/api/overview?subject=default", headers=LOCAL).json()
    assert other["quiet_phones"] == []                        # another person's phone is not shown
    assert web.post(f"{API}/connections/{phone}/revoke", json={}, headers=LOCAL).status_code == 200
    assert web.get("/api/overview?subject=alex", headers=LOCAL).json()["quiet_phones"] == []


def test_token_never_logged(caplog, fake):
    caplog.set_level("DEBUG")
    fake.post("/v1/batches", content=gzip.compress(body([sample()])), headers=headers())
    assert TOKEN not in caplog.text and admin.token_sha256(TOKEN) not in caplog.text
    assert base64.b64encode(TOKEN.encode()).decode() not in caplog.text
