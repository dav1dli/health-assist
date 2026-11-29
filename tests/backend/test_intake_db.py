"""Intake write path against the throwaway database (synthetic data only).

Upload → worker extraction (real tools, isolated child process) → draft request → agent
proposal → form revision → decision → filed rows; file as unverified; stale views,
integrity failures and a bundle round trip of the new tables.

The agent side (claim_draft) has no login yet; the tests call it as the superuser, like
the intake service will with its own login.
"""

from __future__ import annotations

import copy
import json
import shutil
import uuid

import pytest
from conftest import HAS_TEST_DB, cli, create_test_database, drop_test_database, make_base_env, make_secrets_dir, \
    superuser_query
from test_intake_unit import LEGACY_INPUT, text_image, text_pdf, encoded

from health_assist import clinical, db, jobs
from health_assist.config import Settings
from health_assist.intake import store, view

pytestmark = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]

SUBJECT = "alex"
USER = "google:user@example.com"
AGENT = "agent:hermes"
PAGE = ("SYNTHETIC LAB REPORT\nName: ALEX. EXAMPLE\nExamplol 5 mg\nMarker <4.2 mmol/L Serum\nExamplol 12.50\n"
        "Total 12.50\n")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("intake") / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        superuser_query(environment, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def settings(env):
    return Settings.from_env(env)


def write(settings, action):
    with db.connect(settings, "web_write") as conn:
        result = action(conn)
        conn.commit()
        return result


def read(settings, action):
    with db.connect(settings, "web_read") as conn:
        return action(conn)


def run_worker(settings) -> dict:
    with jobs.Worker(settings, actor="worker:test") as worker:
        outcome = worker.run_next()
    assert outcome.kind == "intake_extract" and outcome.state == "succeeded", outcome
    return outcome.result


def status(settings, document_id) -> str:
    items = read(settings, lambda c: view.queue(c, SUBJECT, limit=100))["items"]
    return {i["document_id"]: i["status"] for i in items}.get(str(document_id), "not_queued")


def upload(settings, name, data, channel="web"):
    return write(settings, lambda c: store.receive(c, SUBJECT, name, data, channel, USER))


def claim(env, request_id=None):
    return superuser_query(env, "SELECT (intake.claim_draft(%s, %s)).id", (request_id, AGENT))[0][0]


def test_upload_extract_draft_review_accept(env, settings):
    received = upload(settings, "../scans/report.md", PAGE.encode())
    doc = uuid.UUID(received["document_id"])
    assert (received["status"], received["duplicate"], received["filename"]) == ("received", False, "report.md")
    assert status(settings, doc) == "extracting"
    assert upload(settings, "copy.md", PAGE.encode())["duplicate"] is True

    assert run_worker(settings) == {"extracted": 1, "failed": 0, "failure_codes": {}}
    assert status(settings, doc) == "awaiting_draft"
    pages = read(settings, lambda c: view.pages(c, SUBJECT, doc))
    assert pages["pages"] == [PAGE] and pages["extraction_method"] == "markdown_text"
    source = pages["source_sha256"]

    # The user asks the agent for a draft; the agent claims it and proposes.
    request = write(settings, lambda c: store.request_draft(c, SUBJECT, doc, source, None, "only page 1", "web", USER))
    assert status(settings, doc) == "draft_requested"
    with pytest.raises(store.Conflict):
        write(settings, lambda c: store.request_draft(c, SUBJECT, doc, source, None, None, "web", USER))
    assert str(claim(env)) == request["id"]
    assert status(settings, doc) == "drafting"
    first = write(settings, lambda c: store.propose(c, SUBJECT, doc, source, None, LEGACY_INPUT, AGENT,
                                                    uuid.UUID(request["id"])))
    assert (first["revision"], first["duplicate"]) == (1, False)
    detail = read(settings, lambda c: view.detail(c, SUBJECT, doc))
    assert detail["proposal"]["hash_verified"] is True
    assert detail["proposal"]["payload"]["extraction_model"] == "agent-configured-model"
    assert [r["status"] for r in detail["draft_requests"]] == ["proposed"]
    assert status(settings, doc) == "pending"

    # A quote the page does not contain is refused; the person's correction becomes revision 2.
    wrong = copy.deepcopy(LEGACY_INPUT)
    wrong["laboratories"][0]["source_text"] = "Marker 9.9 mmol/L"
    with pytest.raises(store.InvalidProposal, match="verbatim"):
        write(settings, lambda c: store.propose(c, SUBJECT, doc, source, 1, wrong, USER))
    corrected = copy.deepcopy(LEGACY_INPUT)
    corrected["clarifications"] = []
    with pytest.raises(store.StaleView):
        write(settings, lambda c: store.propose(c, SUBJECT, doc, source, None, corrected, USER))
    second = write(settings, lambda c: store.propose(c, SUBJECT, doc, source, 1, corrected, USER))
    assert second["revision"] == 2

    with pytest.raises(store.StaleView):
        write(settings, lambda c: store.decide(c, SUBJECT, doc, source, 1, first["sha256"], "accept", "ok", False, USER))
    decided = write(settings, lambda c: store.decide(c, SUBJECT, doc, source, 2, second["sha256"], "accept",
                                                     "Matches the original", False, USER))
    assert decided["accepted"] is True and status(settings, doc) == "not_queued"

    accepted = superuser_query(env, "SELECT a.revision, f.path, d.kind, d.content FROM health.accepted_intakes a "
                                    "JOIN health.source_files f ON f.id = a.source_file_id "
                                    "JOIN health.documents d ON d.source_file_id = f.id WHERE a.document_id = %s", (doc,))
    assert accepted[0][:3] == (2, f"intake/{source}.md", "pharmacy_receipt")
    assert "human_form" in accepted[0][3] and "SYNTHETIC LAB REPORT" in accepted[0][3]
    counts = superuser_query(env, "SELECT (SELECT count(*) FROM health.medication_orders WHERE document_id = %(d)s), "
                                  "(SELECT count(*) FROM health.pharmacy_items WHERE document_id = %(d)s), "
                                  "(SELECT result_text FROM health.intake_laboratory_results WHERE document_id = %(d)s)",
                             {"d": doc})
    assert counts[0] == (1, 1, "<4.2")
    library = read(settings, lambda c: clinical.list_documents(c, SUBJECT))["items"]
    assert [d["origin"] for d in library if d["path"] == f"intake/{source}.md"] == ["intake_upload"]
    events = [e["event"] for e in read(settings, lambda c: view.detail(c, SUBJECT, doc))["events"]]
    assert events == ["uploaded", "extracted", "draft_requested", "draft_claimed", "proposed", "proposed", "decided"]

    with pytest.raises(store.Refused, match="immutable"):
        write(settings, lambda c: store.propose(c, SUBJECT, doc, source, 2, corrected, USER))


def test_pdf_ocr_and_file_unverified(env, settings):
    scan = upload(settings, "scan.pdf", encoded(text_image(["SYNTHETIC SCAN", "Marker 42"]), "PDF", resolution=150))
    layered = upload(settings, "layered.pdf", text_pdf([["Layered synthetic page"]]), channel="cli")
    assert run_worker(settings)["extracted"] == 2
    detail = read(settings, lambda c: view.detail(c, SUBJECT, uuid.UUID(scan["document_id"])))
    assert detail["extraction_method"] == "local_ocr" and detail["page_count"] == 1
    filed = write(settings, lambda c: store.file_unverified(c, SUBJECT, uuid.UUID(layered["document_id"]),
                                                            layered["sha256"], USER))
    again = write(settings, lambda c: store.file_unverified(c, SUBJECT, uuid.UUID(layered["document_id"]),
                                                            layered["sha256"], USER))
    assert again == {"filed_document_id": filed["filed_document_id"], "duplicate": True}
    text = read(settings, lambda c: clinical.read_document(c, SUBJECT, filed["filed_document_id"]))
    assert "UNVERIFIED DOCUMENT TRANSCRIPTION" in json.dumps(text) and "Layered synthetic page" in json.dumps(text)


def test_failed_extraction_and_retry(env, settings):
    blank = upload(settings, "blank.png", encoded(text_image([], size=(400, 300)), "PNG"))
    doc = uuid.UUID(blank["document_id"])
    assert run_worker(settings)["failure_codes"] == {"unreadable": 1}
    assert status(settings, doc) == "extraction_failed"
    detail = read(settings, lambda c: view.detail(c, SUBJECT, doc))
    assert detail["failure_code"] == "unreadable" and detail["page_count"] is None
    with pytest.raises(store.Refused):  # nothing extracted: nothing to file
        write(settings, lambda c: store.retry_extraction(c, SUBJECT, uuid.uuid4(), USER))
    write(settings, lambda c: store.retry_extraction(c, SUBJECT, doc, USER))
    assert status(settings, doc) == "extracting"
    assert run_worker(settings)["failed"] == 1


def test_refusals(env, settings):
    with pytest.raises(store.InvalidUpload):
        upload(settings, "letter.docx", b"PK\x03\x04 synthetic")
    with pytest.raises(store.InvalidUpload):
        upload(settings, "notes.txt", b"plain text")
    pending = upload(settings, "pending.md", b"Pending synthetic page Examplol 5 mg")
    doc = uuid.UUID(pending["document_id"])
    with pytest.raises(view.UploadNotFound):  # not extracted yet
        write(settings, lambda c: store.file_unverified(c, SUBJECT, doc, pending["sha256"], USER))
    run_worker(settings)
    with pytest.raises(store.StaleView):
        write(settings, lambda c: store.file_unverified(c, SUBJECT, doc, "0" * 64, USER))
    with pytest.raises(view.UploadNotFound):  # another subject's view of the upload
        write(settings, lambda c: store.file_unverified(c, "default", doc, pending["sha256"], USER))

    # A stored proposal whose payload no longer matches its hash is never filed.
    request = write(settings, lambda c: store.request_draft(c, SUBJECT, doc, pending["sha256"], None, None, "web", USER))
    claim(env, request["id"])
    proposal = {"document_type": "prescription", "title": "Synthetic", "summary": "",
                "medications": [{"page": 1, "source_text": "Examplol 5 mg", "drug_name": "Examplol"}]}
    with pytest.raises(store.Refused, match="not claimed"):
        write(settings, lambda c: store.propose(c, SUBJECT, doc, pending["sha256"], None, proposal, USER,
                                                uuid.UUID(request["id"])))
    first = write(settings, lambda c: store.propose(c, SUBJECT, doc, pending["sha256"], None, proposal, AGENT,
                                                    uuid.UUID(request["id"])))
    superuser_query(env, "UPDATE intake.proposals SET payload = jsonb_set(payload, '{title}', '\"Changed\"') "
                         "WHERE document_id = %s RETURNING revision", (doc,))
    with pytest.raises(view.IntegrityFailure):
        write(settings, lambda c: store.decide(c, SUBJECT, doc, pending["sha256"], 1, first["sha256"], "accept",
                                               "ok", False, USER))
    assert read(settings, lambda c: view.detail(c, SUBJECT, doc))["proposal"]["hash_verified"] is False
    with pytest.raises(store.Refused, match="reason"):
        write(settings, lambda c: store.decide(c, SUBJECT, doc, pending["sha256"], 1, first["sha256"], "reject",
                                               "  ", False, USER))


def test_bundle_round_trip_carries_the_new_tables(env, settings, tmp_path):
    password = tmp_path / "bundle.pw"
    password.write_text("synthetic-bundle-password\n")
    password.chmod(0o600)
    bundle = tmp_path / "intake.bundle"
    exported = cli(env, "bundle", "export", "--output", str(bundle), "--password-file", str(password))
    assert exported.returncode == 0, exported.stderr
    target = create_test_database(make_base_env(make_secrets_dir(tmp_path / "s")))
    try:
        assert cli(target, "db", "migrate").returncode == 0
        loaded = cli(target, "bundle", "load", "--bundle", str(bundle), "--password-file", str(password))
        assert loaded.returncode == 0, loaded.stderr
        query = ("SELECT (SELECT count(*) FROM intake.uploads), (SELECT count(*) FROM intake.draft_requests), "
                 "(SELECT count(*) FROM intake.events), (SELECT count(*) FROM ops.jobs WHERE kind = 'intake_extract')")
        assert superuser_query(target, query) == superuser_query(env, query)
        assert superuser_query(target, "SELECT count(*) FROM intake.uploads")[0][0] > 0
    finally:
        drop_test_database(target)
