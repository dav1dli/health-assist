"""The intake service (agent drafting) against the throwaway database, over HTTP and MCP.

A person uploads and requests a draft through the web routes; the agent works through the
intake service: pending → claim → read page → page image → transcribe → propose. Then the
person corrects the transcription, which makes the agent's revision unacceptable until a
new revision quotes the current transcription. Synthetic documents only.
"""

from __future__ import annotations

import base64
import shutil

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, make_base_env,
                      make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient
from test_intake_unit import text_pdf

from health_assist import db, jobs
from health_assist.config import Settings
from health_assist.intake_service import create_app as create_intake_app
from health_assist.web import create_app

pytestmark = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]

USER = google_headers("user@example.com")
TOKEN = "s" * 48
AGENT = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("intake-svc") / "s")))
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


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


class Mcp:
    def __init__(self, client):
        self.client, self.next_id = client, 1
        self.post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "test", "version": "1"}})

    def post(self, method, params):
        self.next_id += 1
        response = self.client.post("/mcp", headers=AGENT, json={"jsonrpc": "2.0", "id": self.next_id,
                                                                  "method": method, "params": params})
        assert response.status_code == 200, response.text
        return response.json()

    def call(self, name, **arguments):
        result = self.post("tools/call", {"name": name, "arguments": arguments})["result"]
        return result.get("structuredContent", result)


def test_agent_drafts_from_the_page_image(env, settings, web, intake):
    page = ["SYNTHETIC RECEIPT", "T0TAL 3B3,8O"]
    created = ok(web.post("/api/intake/uploads", params={"filename": "receipt.pdf"}, content=text_pdf([page]),
                          headers={**USER, "Content-Type": "application/octet-stream"}), 201)
    doc, source = created["document_id"], created["sha256"]
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"

    # The boundary: token required, nothing pending yet.
    assert intake.post("/v1/pending", json={}).status_code == 401
    assert ok(intake.post("/v1/pending", headers=AGENT, json={}))["data"]["items"] == []
    mcp = Mcp(intake)
    tools = {tool["name"] for tool in mcp.post("tools/list", {})["result"]["tools"]}
    assert tools == {"intake_pending_drafts", "intake_claim_draft", "intake_read_page", "intake_page_image",
                     "intake_transcribe", "intake_propose", "intake_fail_draft", "intake_recent_uploads",
                     "intake_request_revision"}
    assert mcp.call("intake_claim_draft")["empty"] is True

    request = ok(web.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER,
                          json={"expected_source": source, "note": "the total", "consent": True}), 201)
    pending_ids = ok(intake.post("/v1/pending", headers=AGENT, json={}))["data"]["items"]
    assert [(i["id"], i["document_id"]) for i in pending_ids] == [(request["id"], doc)]
    pending = mcp.call("intake_pending_drafts")["data"]["items"]
    assert pending[0]["note"] == "the total" and pending[0]["page_count"] == 1 and "pages" not in pending[0]

    # Reading before claiming is refused; then claim, read, look.
    assert mcp.call("intake_read_page", request_id=request["id"], page=1)["error"] == "intake_refused"
    claim = mcp.call("intake_claim_draft")["data"]
    assert claim["request_id"] == request["id"] and claim["has_page_images"] is True
    text = mcp.call("intake_read_page", request_id=request["id"], page=1)["data"]
    assert "T0TAL 3B3,8O" in text["ocr_text"] and text["transcription_version"] is None
    image = mcp.post("tools/call", {"name": "intake_page_image",
                                    "arguments": {"request_id": request["id"], "page": 1, "part": "top"}})["result"]
    blocks = {block["type"]: block for block in image["content"]}
    assert blocks["image"]["mimeType"] == "image/png"
    assert base64.b64decode(blocks["image"]["data"]).startswith(b"\x89PNG\r\n\x1a\n")
    assert mcp.call("intake_read_page", request_id=request["id"], page=2)["error"] == "intake_refused"

    # Transcribe (one text per page) and propose with quotes from the transcription.
    assert mcp.call("intake_transcribe", request_id=request["id"], pages=["a", "b"])["error"] == "intake_refused"
    version = mcp.call("intake_transcribe", request_id=request["id"], pages=["SYNTHETIC RECEIPT\nTOTAL 383,80"],
                       model="synthetic-vision")["data"]["transcription_version"]
    proposal = {"document_type": "pharmacy_receipt", "title": "Synthetic receipt", "summary": "",
                "pharmacy": {"page": 1, "source_text": "TOTAL 383,80", "quote_source": "transcription",
                             "total_price": "383.80", "items": []}}
    wrong = {**proposal, "pharmacy": {**proposal["pharmacy"], "quote_source": None}}
    assert "OCR text" in mcp.call("intake_propose", request_id=request["id"], proposal=wrong)["message"]
    proposed = mcp.call("intake_propose", request_id=request["id"], proposal=proposal)["data"]
    assert proposed["revision"] == 1
    assert mcp.call("intake_propose", request_id=request["id"], proposal=proposal)["error"] == "intake_refused"

    detail = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))
    payload = detail["proposal"]["payload"]
    assert payload["transcription_version"] == version and payload["pharmacy"]["quote_source"] == "transcription"
    assert payload["pharmacy"]["currency"] == "EUR" and payload["clarifications"]  # default currency, marked
    assert detail["transcription"]["source"] == "model_image" and detail["transcription"]["model"] == "synthetic-vision"
    assert detail["draft_requests"][-1]["status"] == "proposed"
    pages = ok(web.get(f"/api/intake/documents/{doc}/pages", headers=USER))
    assert pages["transcription"]["pages"] == ["SYNTHETIC RECEIPT\nTOTAL 383,80"]

    # The person corrects the transcription: the agent's revision cannot be accepted any more.
    ok(web.post(f"/api/intake/documents/{doc}/transcriptions", headers=USER,
                json={"expected_source": source, "expected_version": None, "pages": ["x"]}), 409)
    corrected = ok(web.post(f"/api/intake/documents/{doc}/transcriptions", headers=USER,
                            json={"expected_source": source, "expected_version": version,
                                  "pages": ["SYNTHETIC RECEIPT\nTOTAL 383,80 EUR"]}), 201)
    decision = {"expected_source": source, "expected_revision": 1, "expected_proposal": proposed["sha256"],
                "decision": "accept", "reason": "checked", "acknowledge_clarifications": True}
    refused = web.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json=decision)
    assert refused.status_code == 409 and "transcription" in refused.json()["message"]
    revised = ok(web.post(f"/api/intake/documents/{doc}/proposals", headers=USER, json={
        "expected_source": source, "expected_revision": 1,
        "proposal": {**proposal, "pharmacy": {**proposal["pharmacy"], "source_text": "TOTAL 383,80 EUR",
                                              "currency": "EUR"}}}), 201)
    detail = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))
    assert detail["proposal"]["payload"]["transcription_version"] == corrected["version"]
    ok(web.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json={
        **decision, "expected_revision": 2, "expected_proposal": revised["sha256"], "acknowledge_clarifications": False}))
    filed = superuser_query(env, "SELECT d.content FROM health.accepted_intakes a JOIN health.documents d "
                                 "ON d.source_file_id = a.source_file_id WHERE a.document_id = %s", (doc,))[0][0]
    assert "TOTAL 383,80 EUR" in filed and "T0TAL 3B3,8O" in filed


def test_intake_login_cannot_decide(settings):
    with db.connect(settings, "intake_agent") as conn:
        assert conn.execute("SELECT current_user AS u").fetchone()["u"] == "health_intake_agent"
        for statement in ("SELECT 1 FROM health.documents LIMIT 1",
                          "SELECT intake.decide(NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)"):
            with pytest.raises(Exception) as caught:
                conn.execute(statement)
            assert getattr(caught.value, "sqlstate", None) == "42501"
            conn.rollback()


def test_boundary_refusals(intake):
    assert intake.get("/healthz").json() == {"status": "alive"}
    assert intake.post("/v1/pending", headers={**AGENT, "Origin": "https://example.com"}, json={}).status_code == 403
    assert intake.post("/v1/pending?x=1", headers=AGENT, json={}).status_code == 400
    assert intake.get("/v1/pending", headers=AGENT).status_code == 405
    unknown = intake.post("/mcp", headers=AGENT, json={"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                                       "params": {"name": "intake_claim_draft",
                                                                  "arguments": {"request_id": None, "subject": "x"}}})
    assert unknown.json()["error"]["code"] == -32602


def test_answers_to_open_questions_reach_the_agent(env, settings, web, intake):
    """The person answers an open question in the web; the agent gets the answer with its
    claim, resolves the question in the next revision, and the history shows it."""
    page = ["SYNTHETIC RECEIPT TWO", "TOTAL 12,50", "Examplol 12,50"]
    created = ok(web.post("/api/intake/uploads", params={"filename": "receipt-two.pdf"}, content=text_pdf([page]),
                          headers={**USER, "Content-Type": "application/octet-stream"}), 201)
    doc, source = created["document_id"], created["sha256"]
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"
    mcp = Mcp(intake)
    ok(web.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER,
                json={"expected_source": source, "consent": True}), 201)
    claim = mcp.call("intake_claim_draft")["data"]
    assert claim["answers"] == []
    proposal = {"document_type": "pharmacy_receipt", "title": "Synthetic receipt two", "summary": "",
                "pharmacy": {"page": 1, "source_text": "TOTAL 12,50", "total_price": "12.50", "items": []},
                "clarifications": ["Is the product name complete?"]}
    first = mcp.call("intake_propose", request_id=claim["request_id"], proposal=proposal)["data"]
    detail = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))
    questions = detail["proposal"]["payload"]["clarifications"]
    assert len(questions) == 2 and questions[0] == "Is the product name complete?"  # plus the EUR default

    # Answers: only for open questions of the base revision; empty boxes are left out.
    refused = web.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER, json={
        "expected_source": source, "base_revision": 1, "consent": True,
        "answers": [{"question": "Something else?", "answer": "yes"}]})
    assert refused.status_code == 409 and refused.json()["error"] == "stale_view"
    nothing = web.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER, json={
        "expected_source": source, "base_revision": 1, "consent": True,
        "answers": [{"question": questions[0], "answer": "  "}]})
    assert nothing.status_code == 409 and nothing.json()["error"] == "intake_refused"
    request = ok(web.post(f"/api/intake/documents/{doc}/draft-requests", headers=USER, json={
        "expected_source": source, "base_revision": 1, "consent": True, "note": None,
        "answers": [{"question": questions[0], "answer": "Yes, it is complete"},
                    {"question": questions[1], "answer": "EUR is right"}]}), 201)
    detail = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))
    assert detail["draft_requests"][-1]["answers"][1] == {"question": questions[1], "answer": "EUR is right"}

    # The agent sees the answers, resolves the first question and keeps the currency question open.
    claim = mcp.call("intake_claim_draft")["data"]
    assert claim["request_id"] == request["id"] and claim["base_revision"] == 1
    assert [a["answer"] for a in claim["answers"]] == ["Yes, it is complete", "EUR is right"]
    revised = {**claim["base_proposal"], "title": "Synthetic receipt two (revised)", "clarifications": [questions[1]]}
    revised.pop("extraction_model", None)
    second = mcp.call("intake_propose", request_id=claim["request_id"], expected_revision=1, proposal=revised)["data"]
    assert second["revision"] == 2 and second["sha256"] != first["sha256"]

    history = ok(web.get(f"/api/intake/documents/{doc}", headers=USER))["revisions"]
    assert [item["revision"] for item in history] == [2, 1]
    latest = history[0]
    assert latest["request"]["id"] == request["id"] and latest["actor"]
    assert [(a["answer"], a["outcome"]) for a in latest["request"]["answers"]] == [
        ("Yes, it is complete", "resolved"), ("EUR is right", "still_open")]
    assert latest["changes"]["questions"] == {"resolved": [questions[0]], "added": [], "kept": [questions[1]]}
    assert {"field": "title", "before": "Synthetic receipt two", "after": "Synthetic receipt two (revised)"} \
        in latest["changes"]["fields"]
    assert history[1]["changes"] is None and history[1]["request"]["answers"] == []
    earlier = ok(web.get(f"/api/intake/documents/{doc}/revisions/1", headers=USER))
    assert earlier["revision"] == 1 and earlier["hash_verified"] and earlier["payload"]["title"] == "Synthetic receipt two"
    assert web.get(f"/api/intake/documents/{doc}/revisions/9", headers=USER).status_code == 404
