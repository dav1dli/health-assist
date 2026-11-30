"""Telegram intake against the throwaway database (synthetic data only).

The operator links a Telegram user (CLI); the plugin's calls go to the intake service:
upload with consent → the worker reads the text → the draft request appears → the agent
drafts (MCP) → review card → Accept → the web app shows the choice and a person confirms it.
"""

from __future__ import annotations

import base64
import shutil

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, make_base_env,
                      make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient
from test_intake_service import TOKEN, Mcp, ok

from health_assist import jobs
from health_assist.config import Settings
from health_assist.intake_service import create_app as create_intake_app
from health_assist.web import create_app

pytestmark = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]

USER = google_headers("user@example.com")
PLUGIN = {"Authorization": f"Bearer {TOKEN}"}
CHAT_USER = "123456789"
PAGE = b"SYNTHETIC CHAT RECEIPT\nTotal 12,50 EUR\n"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("intake-chat") / "s")))
    try:
        assert cli(environment, "db", "migrate").returncode == 0
        superuser_query(environment, "SELECT health.create_subject('alex', 'Synthetic', 'UTC', 'test')")
        superuser_query(environment, "SELECT access.create_principal('google', 'user@example.com', 'user', 'alex', 'test')")
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def settings(env):
    return Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000",
                              "HEALTH_INTAKE_ALLOWED_HOSTS": "testserver"})


@pytest.fixture(scope="module")
def web(settings):
    with TestClient(create_app(settings)) as client:
        yield client


@pytest.fixture(scope="module")
def intake(settings):
    with TestClient(create_intake_app(settings, token=TOKEN)) as client:
        yield client


def upload(intake, consent, data=PAGE, user=CHAT_USER, filename="chat-receipt.md"):
    return intake.post("/v1/chat/upload", headers=PLUGIN, json={
        "telegram_user_id": user, "filename": filename, "content_base64": base64.b64encode(data).decode(),
        "consent": consent})


def test_link_commands(env):
    refused = cli(env, "access", "link-telegram", CHAT_USER, "--subject", "alex", "--as", "nobody@example.com")
    assert refused.returncode != 0 and "principal" in refused.stderr
    assert cli(env, "access", "link-telegram", "bot", "--subject", "alex", "--as", "local:admin").returncode != 0
    linked = cli(env, "access", "link-telegram", CHAT_USER, "--subject", "alex", "--as", "USER@example.com")
    assert linked.returncode == 0, linked.stderr
    assert "google:user@example.com" in cli(env, "access", "telegram-links").stdout


def test_telegram_upload_draft_review_and_web_confirmation(env, settings, web, intake):
    refused = upload(intake, True, user="999999999")
    assert refused.status_code == 409 and "not linked" in refused.json()["message"]
    assert intake.post("/v1/chat/upload", headers=PLUGIN, json={"telegram_user_id": CHAT_USER, "filename": "x.md",
                                                                 "content_base64": "%%%%", "consent": True}).status_code == 400
    stored = ok(upload(intake, True))["data"]
    doc = stored["document_id"]
    assert stored["draft_requested"] is True and stored["duplicate"] is False
    assert ok(intake.post("/v1/pending", headers=PLUGIN, json={}))["data"]["items"] == []  # text not read yet
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"
    pending = ok(intake.post("/v1/pending", headers=PLUGIN, json={}))["data"]["items"]
    assert [item["document_id"] for item in pending] == [doc]

    # A card before any draft is refused; the agent drafts.
    assert "no draft" in intake.post("/v1/chat/review-card", headers=PLUGIN,
                                     json={"telegram_user_id": CHAT_USER, "document_id": doc}).json()["message"]
    mcp = Mcp(intake)
    request_id = mcp.call("intake_claim_draft")["data"]["request_id"]
    proposal = {"document_type": "pharmacy_receipt", "title": "Synthetic chat receipt", "summary": "",
                "pharmacy": {"page": 1, "source_text": "Total 12,50 EUR", "total_price": "12.50", "currency": "EUR",
                             "items": []}}
    assert mcp.call("intake_propose", request_id=request_id, proposal=proposal)["data"]["revision"] == 1
    recent = mcp.call("intake_recent_uploads")["data"]["items"]
    assert recent[0]["document_id"] == doc and recent[0]["revision"] == 1 and "pages" not in recent[0]

    # Review card and Accept: recorded as a choice only.
    card = ok(intake.post("/v1/chat/review-card", headers=PLUGIN,
                          json={"telegram_user_id": CHAT_USER, "document_id": doc}))["data"]
    assert card["revision"] == 1 and card["proposal"]["title"] == "Synthetic chat receipt"
    other = intake.post("/v1/chat/review-intent", headers=PLUGIN,
                        json={"telegram_user_id": "999999999", "card_id": card["card_id"], "choice": "accept"})
    assert other.status_code == 409
    choice = ok(intake.post("/v1/chat/review-intent", headers=PLUGIN,
                            json={"telegram_user_id": CHAT_USER, "card_id": card["card_id"], "choice": "accept"}))["data"]
    assert choice == {"document_id": doc, "revision": 1, "choice": "accept", "duplicate": False}
    detail = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))
    assert detail["accepted"] is None and detail["decisions"] == []
    intent = detail["review_intents"][0]
    assert intent["acts_as"] == "google:user@example.com" and intent["proposal_sha256"] == detail["proposal"]["sha256"]
    queue = ok(web.get("/api/intake/queue", headers=USER))["items"]
    assert queue[0]["review_intent_count"] == 1
    assert detail["draft_requests"][0]["channel"] == "telegram"

    # The person confirms in the web app.
    ok(web.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json={
        "expected_source": detail["source_sha256"], "expected_revision": 1,
        "expected_proposal": detail["proposal"]["sha256"], "decision": "accept",
        "reason": "Confirming the accept chosen in Telegram", "acknowledge_clarifications": False}))
    assert ok(web.get(f"/api/intake/documents/{doc}", headers=USER))["accepted"]["revision"] == 1


def test_chat_revision_and_unlink(env, settings, intake):
    stored = ok(upload(intake, False, data=b"Synthetic second chat upload Examplol 5 mg\n", filename="second.md"))["data"]
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"
    assert ok(intake.post("/v1/pending", headers=PLUGIN, json={}))["data"]["items"] == []  # no consent, no draft
    mcp = Mcp(intake)
    refused = mcp.call("intake_request_revision", document_id=stored["document_id"], note="please draft")
    assert refused["error"] == "intake_refused"  # the agent cannot start drafting without consent
    unlinked = cli(env, "access", "unlink-telegram", CHAT_USER)
    assert unlinked.returncode == 0 and "unlinked" in unlinked.stdout
    assert upload(intake, True).status_code == 409
