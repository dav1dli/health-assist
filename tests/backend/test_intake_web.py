"""Intake web API against the throwaway database (synthetic data only).

| Identity             | Role   | Subject |
|----------------------|--------|---------|
| admin@example.com    | admin  | all     |
| user@example.com     | user   | alex    |
| reader@example.com   | reader | alex    |
| other@example.com    | user   | blake   |
"""

from __future__ import annotations

import copy
import shutil

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, make_base_env,
                      make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient
from test_intake_unit import LEGACY_INPUT, text_pdf

from health_assist import jobs
from health_assist.config import Settings
from health_assist.web import create_app

pytestmark = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]

ADMIN = google_headers("admin@example.com")
USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")
OTHER = google_headers("other@example.com")
PAGE = ("SYNTHETIC LAB REPORT\nName: ALEX. EXAMPLE\nExamplol 5 mg\nMarker <4.2 mmol/L Serum\nExamplol 12.50\n"
        "Total 12.50\n")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("intake-web") / "s")))
    try:
        assert cli(environment, "db", "migrate").returncode == 0
        for key in ("alex", "blake"):
            superuser_query(environment, "SELECT health.create_subject(%s, 'Synthetic', 'UTC', 'test')", (key,))
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex"),
                                     ("reader@example.com", "reader", "alex"), ("other@example.com", "user", "blake")):
            superuser_query(environment, "SELECT access.create_principal('google', %s, %s, %s, 'test')",
                            (email, role, subject))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def settings(env):
    return Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000"})


@pytest.fixture(scope="module")
def client(settings):
    with TestClient(create_app(settings)) as client:
        yield client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"] == code, response.text


def put_file(client, headers, filename, data, content_type="application/octet-stream"):
    return client.post("/api/intake/uploads", params={"filename": filename}, content=data,
                       headers={**headers, "Content-Type": content_type})


def run_worker(settings):
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"


def test_upload_review_and_accept_over_http(client, settings):
    error(put_file(client, READER, "report.md", PAGE.encode()), 403, "forbidden")
    error(put_file(client, USER, "report.md", PAGE.encode(), "application/json"), 415, "octet_stream_required")
    error(put_file(client, USER, "report.txt", b"plain text"), 400, "invalid_upload")
    error(client.post("/api/intake/uploads", params={"filename": "big.pdf"}, content=b"%PDF-" + b"0" * (10 << 20),
                      headers={**USER, "Content-Type": "application/octet-stream"}), 413, "request_too_large")
    created = ok(put_file(client, USER, "report.md", PAGE.encode()), 201)
    doc = created["document_id"]
    assert ok(put_file(client, USER, "again.md", PAGE.encode()))["duplicate"] is True
    queue = ok(client.get("/api/intake/queue", headers=READER))["items"]
    assert [(i["document_id"], i["status"]) for i in queue] == [(doc, "extracting")]
    assert ok(client.get("/api/intake/queue", headers=OTHER))["items"] == []
    error(client.get(f"/api/intake/documents/{doc}", headers=OTHER), 404, "document_not_found")
    assert ok(client.get(f"/api/intake/documents/{doc}", headers=READER))["status"] == "extracting"

    run_worker(settings)
    pages = ok(client.get(f"/api/intake/documents/{doc}/pages", headers=READER))
    source = pages["source_sha256"]
    assert pages["pages"] == [PAGE]
    original = client.get(f"/api/intake/documents/{doc}/original", headers=READER)
    assert original.status_code == 200 and original.content == PAGE.encode()

    # Draft request: consent is required; the open request blocks a second one.
    error(client.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER,
                      json={"expected_source": source}), 422, "invalid_request")
    request = ok(client.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER,
                             json={"expected_source": source, "note": "only page 1", "consent": True}), 201)
    error(client.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER,
                      json={"expected_source": source, "consent": True}), 409, "draft_request_open")
    ok(client.post(f"/api/intake/draft-requests/{request['id']}/cancel", headers=USER, json={}))

    # The person's own revision through the form, then acceptance.
    bad = copy.deepcopy(LEGACY_INPUT)
    bad["medications"][0]["source_text"] = "Not on the page"
    error(client.post(f"/api/intake/documents/{doc}/proposals", headers=USER,
                      json={"expected_source": source, "expected_revision": None, "proposal": bad}),
          400, "invalid_proposal")
    first = ok(client.post(f"/api/intake/documents/{doc}/proposals", headers=USER,
                           json={"expected_source": source, "expected_revision": None, "proposal": LEGACY_INPUT}), 201)
    detail = ok(client.get(f"/api/intake/documents/{doc}", headers=READER))
    assert detail["proposal"]["payload"]["extraction_model"] == "human_form" and detail["proposal"]["hash_verified"]
    decision = {"expected_source": source, "expected_revision": 1, "expected_proposal": first["sha256"],
                "decision": "accept", "reason": "Matches the original"}
    error(client.post(f"/api/intake/documents/{doc}/decisions", headers=READER, json=decision), 403, "forbidden")
    error(client.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json=decision), 409, "intake_refused")
    error(client.post(f"/api/intake/documents/{doc}/decisions", headers=USER,
                      json={**decision, "expected_proposal": "0" * 64, "acknowledge_clarifications": True}),
          409, "stale_view")
    accepted = ok(client.post(f"/api/intake/documents/{doc}/decisions", headers=USER,
                              json={**decision, "acknowledge_clarifications": True}))
    assert accepted["accepted"] is True
    assert ok(client.get("/api/intake/queue", headers=USER))["items"] == []
    documents = ok(client.get("/api/clinical/documents", headers=READER))["items"]
    assert [d["origin"] for d in documents if d["filename"] == "report.md"] == ["intake_upload"]


def test_file_unverified_and_admin_subjects(client, settings):
    # An admin uploads for another subject (?subject=); that subject's user then files it.
    response = client.post("/api/intake/uploads", params={"filename": "layered.pdf", "subject": "blake"},
                           content=text_pdf([["Synthetic page for blake"]]),
                           headers={**ADMIN, "Content-Type": "application/octet-stream"})
    created = ok(response, 201)
    run_worker(settings)
    doc = created["document_id"]
    assert ok(client.get("/api/intake/queue", headers=OTHER))["items"][0]["status"] == "awaiting_draft"
    error(client.get(f"/api/intake/documents/{doc}", headers=USER), 404, "document_not_found")
    error(client.post(f"/api/intake/documents/{doc}/file-unverified", headers=OTHER,
                      json={"expected_source": "0" * 64}), 409, "stale_view")
    filed = ok(client.post(f"/api/intake/documents/{doc}/file-unverified", headers=OTHER,
                           json={"expected_source": created["sha256"]}))
    assert filed["duplicate"] is False
    detail = ok(client.get(f"/api/intake/documents/{doc}?subject=blake", headers=ADMIN))
    assert detail["filed_document"]["kind"] == "unverified_document"
    assert [e["event"] for e in detail["events"]] == ["uploaded", "extracted", "filed_unverified"]
    assert detail["events"][0]["actor"] == "google:admin@example.com"


def test_failed_extraction_can_be_retried(client, settings):
    blank_png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    created = ok(put_file(client, USER, "broken.png", blank_png), 201)
    run_worker(settings)
    doc = created["document_id"]
    detail = ok(client.get(f"/api/intake/documents/{doc}", headers=USER))
    assert detail["status"] == "extraction_failed" and detail["failure_code"] == "unreadable"
    assert ok(client.post(f"/api/intake/documents/{doc}/retry-extraction", headers=USER, json={}))["status"] == "received"
    error(client.post(f"/api/intake/documents/{doc}/retry-extraction", headers=USER, json={}), 409, "intake_refused")
    run_worker(settings)


def test_discard_and_reopen(client, settings):
    created = ok(put_file(client, USER, "wrong-scan.md", b"Synthetic wrong scan"), 201)
    doc, source = created["document_id"], created["sha256"]
    error(client.post(f"/api/intake/documents/{doc}/discard", headers=READER,
                      json={"expected_source": source, "reason": "wrong file"}), 403, "forbidden")
    error(client.post(f"/api/intake/documents/{doc}/discard", headers=USER, json={"expected_source": source}),
          422, "invalid_request")
    ok(client.post(f"/api/intake/documents/{doc}/discard", headers=USER,
                   json={"expected_source": source, "reason": "wrong file"}))
    assert doc not in [i["document_id"] for i in ok(client.get("/api/intake/queue", headers=USER))["items"]]
    assert ok(client.get(f"/api/intake/documents/{doc}", headers=USER))["status"] == "discarded"
    ok(client.post(f"/api/intake/documents/{doc}/reopen", headers=USER, json={}))
    run_worker(settings)
    ok(client.post(f"/api/intake/documents/{doc}/discard", headers=USER,
                   json={"expected_source": source, "reason": "a better scan exists"}))
    detail = ok(client.get(f"/api/intake/documents/{doc}", headers=USER))
    assert detail["discarded"] is True and detail["events"][-1]["detail"] == {"reason": "a better scan exists"}
    error(client.post(f"/api/intake/documents/{doc}/file-unverified", headers=USER, json={"expected_source": source}),
          409, "intake_refused")
    again = ok(put_file(client, USER, "wrong-scan.md", b"Synthetic wrong scan"))
    assert again["duplicate"] is True
    assert ok(client.get(f"/api/intake/documents/{doc}", headers=USER))["discarded"] is False
