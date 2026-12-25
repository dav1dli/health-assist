"""Clinical slice and agent API against the throwaway database (synthetic data only).

One database per module, migrated once and seeded with a small invented data set:

| Subject | Data                                                                                |
|---------|-------------------------------------------------------------------------------------|
| default | lab.synthetic.glucose: 5.1 and 5.5 mmol/L, 90 mg/dL, '< 0.5' mmol/L, an unverified  |
|         | unit (6.0), an estimate (7.0); heart_rate (wellbeing): 60 bpm with two source links, |
|         | 80 bpm with one; documents: bundle transcription (evidence file), intake upload    |
|         | with an accepted proposal and mapped assay results, a deleted upload, a tampered   |
|         | upload, evidence files that are tampered, missing, a symlink, an escaping path     |
| alex    | lab.synthetic.glucose 4.4 mmol/L and one document                                   |

Principals: admin@example.com (admin), user@example.com / reader@example.com (alex).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import uuid

import psycopg
import pytest
from conftest import (HAS_TEST_DB, ROOT, cli, create_test_database, drop_test_database, google_headers,
                      local_headers, make_base_env, make_secrets_dir, superuser)
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from health_assist import clinical
from health_assist.agent_api import create_app as create_agent_app
from health_assist.config import Settings
from health_assist.web import create_app
from health_assist.wellbeing import views as wellbeing_views

pytestmark = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOCAL = local_headers()
ADMIN = google_headers("admin@example.com")
USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")
UNKNOWN = google_headers("stranger@example.com")
AGENT_TOKEN = "Agent-synthetic-token_" + "a" * 30
METRIC = "lab.synthetic.glucose"


def sql(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else None


def one(env, query, params=()):
    return sql(env, query, params)[0][0]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- Synthetic data -------------------------------------------------------------------------

class Seed:
    """Inserts invented rows and remembers their ids."""

    def __init__(self, env, docs_dir):
        self.env = env
        self.docs = docs_dir
        self.ids: dict[str, int] = {}

    def file(self, subject, path, data: bytes | None = None, *, domain="clinical", kind=None, digest=None,
             write=True, size=None):
        data = data if data is not None else path.encode()
        digest = digest or sha(data)
        if write and domain == "clinical" and not path.startswith(("intake/", "../")):
            target = self.docs / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return one(self.env, "INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, "
                             "ingest_source) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                   (subject, path, digest, len(data) if size is None else size, kind or path.split("/")[0], domain,
                    "reviewed_medical" if domain == "clinical" else "huawei_health_export"))

    def record(self, subject, file_id, key, *, type_code="laboratory.result", day="2024-01-10"):
        return one(self.env, "INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, "
                             "type_code, collection_date, time_precision, payload) VALUES (%s, %s, %s, %s, %s, %s, "
                             "'day', '{}') RETURNING id",
                   (subject, file_id, key, sha(f"{file_id}:{key}".encode()), type_code, day))

    def observation(self, subject, records, *, metric=METRIC, value="5.1", text=None, qualifier="=", unit="mmol/L",
                    unit_status="confirmed", origin="clinical", quality="valid", day="2024-01-10",
                    reference="3.9-5.5 mmol/L", domain="clinical", start_at=None):
        obs = one(self.env, "INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, value_text, "
                            "qualifier, unit, unit_status, origin, quality_status, reference_text, collection_date, "
                            "start_at, end_at, time_precision, evidence_domain, ingest_source) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'day', %s, %s) RETURNING id",
                  (subject, sha(uuid.uuid4().bytes), metric, value, text, qualifier, unit, unit_status, origin,
                   quality, reference, day, start_at, start_at, domain,
                   "reviewed_medical" if domain == "clinical" else "huawei_health_export"))
        for record in records:
            sql(self.env, "INSERT INTO health.observation_sources (observation_id, record_id, subject_key) "
                          "VALUES (%s, %s, %s)", (obs, record, subject))
        return obs

    def document(self, subject, file_id, content, kind="medical_transcription"):
        return one(self.env, "INSERT INTO health.documents (subject_key, source_file_id, kind, content, trust_note) "
                             "VALUES (%s, %s, %s, %s, 'Synthetic trust note.') RETURNING id",
                   (subject, file_id, kind, content))

    def upload(self, subject, original: bytes, *, stored: bytes | None = None, accepted=True, filename="upload.pdf",
               payload=None):
        upload_id = uuid.uuid4()
        digest = sha(original)
        sql(self.env, "INSERT INTO intake.documents (id, subject_key, sha256, filename, media_type, original, pages, "
                      "extraction_method) VALUES (%s, %s, %s, %s, 'application/pdf', %s, '[\"page\"]', 'pdf_text')",
            (upload_id, subject, digest, filename, stored if stored is not None else original))
        payload = payload or {"document_type": "laboratory", "title": "Synthetic", "document_date": "2024-02-15"}
        proposal = sha(json.dumps(payload).encode())
        sql(self.env, "INSERT INTO intake.proposals (document_id, revision, subject_key, sha256, payload) "
                      "VALUES (%s, 1, %s, %s, %s)", (upload_id, subject, proposal, json.dumps(payload)))
        decision = one(self.env, "INSERT INTO intake.decisions (document_id, revision, subject_key, proposal_sha256, "
                                 "decision, reviewer, reason) VALUES (%s, 1, %s, %s, 'accept', 'local:test', "
                                 "'synthetic') RETURNING id", (upload_id, subject, proposal))
        file_id = self.file(subject, f"intake/{digest}.pdf", original, kind="laboratory", write=False)
        document = self.document(subject, file_id, "Synthetic intake text", kind="laboratory")
        if accepted:
            sql(self.env, "INSERT INTO health.accepted_intakes (document_id, subject_key, revision, proposal_sha256, "
                          "source_file_id, decision_id, payload) VALUES (%s, %s, 1, %s, %s, %s, %s)",
                (upload_id, subject, proposal, file_id, decision, json.dumps(payload)))
        return {"upload_id": upload_id, "file_id": file_id, "document_id": document, "sha256": digest}

    def lab_result(self, subject, upload_id, *, test_name="Synthetic glucose", result="5.4", day="2024-02-15"):
        return one(self.env, "INSERT INTO health.intake_laboratory_results (document_id, subject_key, test_name, "
                             "collection_date, result_text, unit, reference_text, laboratory, evidence) VALUES "
                             "(%s, %s, %s, %s, %s, 'mmol/L', '3.9-5.5', 'Synthetic Lab', %s) RETURNING id",
                   (upload_id, subject, test_name, day, result,
                    json.dumps({"page": 1, "source_text": f"{test_name} {result}"})))

    def mapping(self, subject, result_id, evidence_id, *, result_sha=None):
        mapping_id = uuid.uuid4()
        payload = {"canonical_metric": METRIC,
                   "context": {"alias": "Synthetic glucose", "unit": "mmol/L", "specimen": None, "method": None,
                               "laboratory": "Synthetic Lab", "reference_text": "3.9-5.5"},
                   "evidence_result_id": evidence_id, "evidence_result_sha256": fingerprint(self.env, subject,
                                                                                            evidence_id),
                   "rationale": "synthetic mapping"}
        proposal = sha(json.dumps(payload, sort_keys=True).encode())
        sql(self.env, "INSERT INTO assay.mapping_versions (mapping_id, version, proposal_sha256, payload, "
                      "evidence_result_id, proposed_by) VALUES (%s, 1, %s, %s, %s, 'local:test')",
            (mapping_id, proposal, json.dumps(payload), evidence_id))
        sql(self.env, "INSERT INTO assay.mapping_decisions (mapping_id, version, proposal_sha256, decision, reviewer, "
                      "reason) VALUES (%s, 1, %s, 'approve', 'local:test', 'synthetic approval')", (mapping_id, proposal))
        sql(self.env, "INSERT INTO assay.result_applications (id, result_id, mapping_id, version, proposal_sha256, "
                      "result_sha256, reviewer, reason) VALUES (%s, %s, %s, 1, %s, %s, 'local:test', 'synthetic')",
            (uuid.uuid4(), result_id, mapping_id, proposal, result_sha or fingerprint(self.env, subject, result_id)))
        return mapping_id


def fingerprint(env, subject, result_id):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        conn.row_factory = dict_row
        return clinical.result_fingerprint(clinical._intake_results(conn, subject, [result_id])[result_id])


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    base = tmp_path_factory.mktemp("clinical")
    env = create_test_database(make_base_env(make_secrets_dir(base / "s")))
    docs = base / "docs"
    docs.mkdir()
    token_file = base / "agent_token"
    token_file.write_text(AGENT_TOKEN + "\n")
    env = {**env, "HEALTH_DOCUMENTS_DIR": str(docs), "HEALTH_AGENT_TOKEN_FILE": str(token_file)}
    try:
        result = cli(env, "db", "migrate")
        assert result.returncode == 0, result.stderr
        sql(env, "SELECT health.create_subject('alex', 'Alex Example', 'UTC', 'test')")
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex"),
                                     ("reader@example.com", "reader", "alex")):
            sql(env, "SELECT access.create_principal('google', %s, %s, %s, 'test')", (email, role, subject))
        seed = Seed(env, docs)
        ids = seed.ids

        # Reviewed laboratory bundle: records hang off the original PDF, the document is the transcription.
        pdf = seed.file("default", "originals/lab-a.pdf", b"%PDF-1.4 synthetic lab A")
        rec1, rec2 = seed.record("default", pdf, "lab:1"), seed.record("default", pdf, "lab:2")
        ids["o_51"] = seed.observation("default", [rec1], value="5.1", day="2024-01-10")
        ids["o_55"] = seed.observation("default", [rec2], value="5.5", day="2024-03-10")
        ids["o_mg"] = seed.observation("default", [rec1], value="90", unit="mg/dL", day="2024-02-10",
                                       reference="70-100 mg/dL")
        ids["o_lt"] = seed.observation("default", [rec2], value="0.5", text="< 0.5", qualifier="<", day="2024-04-10")
        ids["o_unv"] = seed.observation("default", [rec1], value="6.0", unit="mmol/l?", unit_status="unverified",
                                        day="2024-05-10")
        ids["o_est"] = seed.observation("default", [rec2], value="7.0", origin="estimated", day="2024-06-10")
        ids["o_pdf_doc"] = seed.document("default", pdf, "Synthetic PDF text layer")
        transcript = seed.file("default", "transcriptions/lab-a.md", b"# Synthetic lab report A\nglucose values\n")
        ids["doc_bundle"] = seed.document("default", transcript, "# Synthetic lab report A\n" + "x" * 9000 + "TAIL")

        # Evidence files that must not be served.
        tampered = seed.file("default", "transcriptions/tampered.md", b"# original synthetic\n")
        (docs / "transcriptions" / "tampered.md").write_bytes(b"# changed synthetic\n")
        ids["doc_tampered"] = seed.document("default", tampered, "tampered")
        missing = seed.file("default", "transcriptions/missing.md", b"# gone\n", write=False)
        ids["doc_missing"] = seed.document("default", missing, "missing")
        link = seed.file("default", "transcriptions/link.md", b"# synthetic outside\n", write=False)
        (base / "outside.md").write_bytes(b"# synthetic outside\n")
        os.symlink(base / "outside.md", docs / "transcriptions" / "link.md")
        ids["doc_link"] = seed.document("default", link, "link")
        escape = seed.file("default", "../outside.md", b"# synthetic outside\n", write=False)
        ids["doc_escape"] = seed.document("default", escape, "escape")

        # Intake-filed document with an accepted proposal and mapped lab results.
        upload = seed.upload("default", b"%PDF-1.4 synthetic upload")
        ids["doc_upload"] = upload["document_id"]
        result = seed.lab_result("default", upload["upload_id"])
        evidence = seed.lab_result("default", upload["upload_id"], result="5.0", day="2024-02-01")
        drifted = seed.lab_result("default", upload["upload_id"], result="9.9", day="2024-02-20")
        seed.mapping("default", result, evidence)
        seed.mapping("default", drifted, evidence, result_sha="0" * 64)  # fingerprint does not match: dropped
        ids["assay_result"] = result

        # Deleted upload (receipt) and an upload whose stored bytes were changed.
        deleted = seed.upload("default", b"%PDF-1.4 synthetic deleted", accepted=False, filename="deleted.pdf")
        sql(env, "INSERT INTO health.document_deletions (document_id, subject_key, filed_document_id, source_file_id, "
                 "source_sha256, deleted_by, reason) VALUES (%s, 'default', %s, %s, %s, 'local:test', 'synthetic')",
            (deleted["upload_id"], deleted["document_id"], deleted["file_id"], deleted["sha256"]))
        ids["doc_deleted"] = deleted["document_id"]
        bad = seed.upload("default", b"%PDF-1.4 synthetic good", stored=b"%PDF-1.4 synthetic EVIL", accepted=False)
        ids["doc_upload_tampered"] = bad["document_id"]

        # Wellbeing: one sample with two provenance links (two files), one with one.
        wf1 = seed.file("default", "huawei/part-1.json", domain="wellbeing")
        wf2 = seed.file("default", "huawei/part-2.json", domain="wellbeing")
        w1, w2 = seed.record("default", wf1, "hr:1", type_code="heart_rate"), seed.record("default", wf2, "hr:1",
                                                                                           type_code="heart_rate")
        w3 = seed.record("default", wf1, "hr:2", type_code="heart_rate")
        seed.observation("default", [w1, w2], metric="heart_rate", value="60", unit="bpm", reference=None,
                         domain="wellbeing", origin="device", start_at="2024-01-10 08:00+00")
        seed.observation("default", [w3], metric="heart_rate", value="80", unit="bpm", reference=None,
                         domain="wellbeing", origin="device", start_at="2024-01-10 09:00+00")

        # Subject alex.
        alex_file = seed.file("alex", "transcriptions/alex.md", b"# Alex synthetic\n")
        alex_record = seed.record("alex", alex_file, "lab:1")
        ids["o_alex"] = seed.observation("alex", [alex_record], value="4.4", day="2024-07-01")
        ids["doc_alex"] = seed.document("alex", alex_file, "# Alex synthetic report")
        yield env, ids, docs
    finally:
        drop_test_database(env)


@pytest.fixture(scope="module")
def env(world):
    return world[0]


@pytest.fixture(scope="module")
def ids(world):
    return world[1]


@pytest.fixture(scope="module")
def client(env):
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as client:
        yield client


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"] == code, response.text


# ---- Role matrix and subject scoping --------------------------------------------------------

def _paths(ids):
    return ("/api/overview", "/api/clinical/labs", f"/api/clinical/labs/{METRIC}/history",
            f"/api/clinical/labs/{METRIC}/summary", "/api/clinical/documents")


@pytest.mark.parametrize("headers, subject, status", [
    (LOCAL, None, 200), (ADMIN, None, 200), (ADMIN, "alex", 200), (ADMIN, "nobody", 404),
    (USER, None, 200), (USER, "alex", 200), (USER, "default", 403),
    (READER, None, 200), (READER, "default", 403), (UNKNOWN, None, 403), (UNKNOWN, "alex", 403),
])
def test_role_matrix(client, ids, headers, subject, status):
    for path in _paths(ids):
        response = client.get(path + (f"?subject={subject}" if subject else ""), headers=headers)
        assert response.status_code == status, (path, response.text)


def test_subject_scoping(client, ids):
    mine = ok(client.get(f"/api/clinical/labs/{METRIC}/history", headers=READER))["items"]
    assert [row["value_num"] for row in mine] == ["4.4"] and {row["subject_key"] for row in mine} == {"alex"}
    admin = ok(client.get(f"/api/clinical/labs/{METRIC}/history?subject=alex", headers=ADMIN))["items"]
    assert [row["id"] for row in admin] == [ids["o_alex"]]
    default = ok(client.get(f"/api/clinical/labs/{METRIC}/history", headers=ADMIN))["items"]
    assert ids["o_alex"] not in [row["id"] for row in default]
    assert [d["document_id"] for d in ok(client.get("/api/clinical/documents", headers=USER))["items"]] == \
        [ids["doc_alex"]]
    for path in (f"/api/clinical/documents/{ids['doc_bundle']}", f"/api/clinical/documents/{ids['doc_upload']}/original"):
        error(client.get(path, headers=READER), 404, "document_not_found")  # another subject's document
    assert ok(client.get(f"/api/clinical/documents/{ids['doc_alex']}", headers=READER))["subject"] == "alex"


# ---- Lab results ----------------------------------------------------------------------------

def test_coverage_groups_without_merging(client):
    body = ok(client.get("/api/clinical/labs", headers=LOCAL))
    groups = {(r["metric"], r["unit"], r["unit_status"], r["origin"], r["qualifier"]): r["count"]
              for r in body["items"]}
    assert groups == {
        (METRIC, "mmol/L", "confirmed", "clinical", "="): 2, (METRIC, "mg/dL", "confirmed", "clinical", "="): 1,
        (METRIC, "mmol/L", "confirmed", "clinical", "<"): 1, (METRIC, "mmol/l?", "unverified", "clinical", "="): 1,
        (METRIC, "mmol/L", "confirmed", "estimated", "="): 1}
    assert all(r["source"] == "reviewed_document" for r in body["items"])
    first = next(r for r in body["items"] if r["unit"] == "mmol/L" and r["qualifier"] == "=" and r["origin"] == "clinical")
    assert (first["first_date"], first["last_date"]) == ("2024-01-10", "2024-03-10")
    assert body["assay_items"] == [{"metric": METRIC, "unit": "mmol/L", "count": 1, "first_date": "2024-02-15",
                                    "last_date": "2024-02-15", "source": "intake_assay"}]


def test_history_rules(client, ids):
    body = ok(client.get(f"/api/clinical/labs/{METRIC}/history", headers=LOCAL))
    items = body["items"]
    assert [r["id"] for r in items] == [ids["o_est"], ids["o_lt"], ids["o_55"], ids["o_mg"], ids["o_51"]]
    assert ids["o_unv"] not in [r["id"] for r in items]  # unverified unit hidden by default
    by_id = {r["id"]: r for r in items}
    assert (by_id[ids["o_lt"]]["qualifier"], by_id[ids["o_lt"]]["value_text"], by_id[ids["o_lt"]]["value_num"]) == \
        ("<", "< 0.5", "0.5")
    assert by_id[ids["o_est"]]["origin"] == "estimated"
    assert by_id[ids["o_51"]]["reference_text"] == "3.9-5.5 mmol/L" and by_id[ids["o_51"]]["value_num"] == "5.1"
    assert by_id[ids["o_51"]]["citations"] == [{"path": "originals/lab-a.pdf", "sha256": sha(b"%PDF-1.4 synthetic lab A"),
                                                "record_key": "lab:1", "type_code": "laboratory.result"}]
    assert all(r["source"] == "reviewed_document" for r in items)
    assay = body["assay_items"]
    assert len(assay) == 1 and assay[0]["source"] == "intake_assay" and assay[0]["id"] == ids["assay_result"]
    assert assay[0]["result_text"] == "5.4" and assay[0]["interpretation"].startswith("reviewed_transcription")
    flagged = ok(client.get(f"/api/clinical/labs/{METRIC}/history?include_unverified=true", headers=LOCAL))["items"]
    assert ids["o_unv"] in [r["id"] for r in flagged] and len(flagged) == 6
    ranged = ok(client.get(f"/api/clinical/labs/{METRIC}/history?start=2024-02-01&end=2024-03-31&limit=1",
                           headers=LOCAL))["items"]
    assert [r["id"] for r in ranged] == [ids["o_55"]]
    assert ok(client.get("/api/clinical/labs/lab.synthetic.none/history", headers=LOCAL)) == \
        {"metric": "lab.synthetic.none", "include_unverified": False, "items": [], "assay_items": []}


def test_summary_pools_exact_values_per_unit(client):
    body = ok(client.get(f"/api/clinical/labs/{METRIC}/summary", headers=LOCAL))
    rows = {r["unit"]: r for r in body["items"]}
    assert set(rows) == {"mg/dL", "mmol/L"}  # never merged, unverified unit absent
    mmol = rows["mmol/L"]
    # Only 5.1 and 5.5: the '< 0.5' bound and the 7.0 estimate are not pooled.
    assert (mmol["count"], mmol["minimum"], mmol["maximum"]) == (2, "5.1", "5.5")
    assert mmol["sample_mean"].startswith("5.3") and mmol["statistic"] == "sample_mean_not_time_weighted"
    assert mmol["citations_truncated"] is False and {c["record_key"] for c in mmol["citations"]} == {"lab:1", "lab:2"}
    assert (rows["mg/dL"]["count"], rows["mg/dL"]["sample_mean"].startswith("90")) == (1, True)
    assert body["excluded_count"] == 3


# ---- Documents ------------------------------------------------------------------------------

def test_document_list_hides_deleted(client, ids):
    items = ok(client.get("/api/clinical/documents?limit=100", headers=LOCAL))["items"]
    listed = [d["document_id"] for d in items]
    assert ids["doc_deleted"] not in listed and ids["doc_bundle"] in listed and ids["doc_upload"] in listed
    assert ids["doc_alex"] not in listed
    upload = next(d for d in items if d["document_id"] == ids["doc_upload"])
    assert upload["origin"] == "intake_upload" and upload["display_date"] == "2024-02-15"
    pdf = next(d for d in items if d["document_id"] == ids["o_pdf_doc"])
    assert (pdf["record_count"], pdf["observation_count"]) == (2, 6)
    error(client.get(f"/api/clinical/documents/{ids['doc_deleted']}", headers=LOCAL), 404, "document_not_found")
    error(client.get(f"/api/clinical/documents/{ids['doc_deleted']}/original", headers=LOCAL), 404,
          "document_not_found")
    found = ok(client.get("/api/clinical/documents?query=SYNTHETIC%20LAB%20REPORT", headers=LOCAL))["items"]
    assert [d["document_id"] for d in found] == [ids["doc_bundle"]]
    page = ok(client.get("/api/clinical/documents?limit=2", headers=LOCAL))
    assert len(page["items"]) == 2 and page["next_offset"] == 2
    assert ok(client.get("/api/clinical/documents?kind=laboratory", headers=LOCAL))["items"][0]["kind"] == "laboratory"


def test_document_detail(client, ids):
    detail = ok(client.get(f"/api/clinical/documents/{ids['doc_bundle']}?limit=100", headers=LOCAL))
    assert detail["text"].startswith("# Synthetic lab report A") and len(detail["text"]) == 100
    assert (detail["offset"], detail["next_offset"], detail["truncated"]) == (0, 100, True)
    assert detail["trust_note"] == "Synthetic trust note." and detail["accepted_proposal"] is None
    assert detail["original"] == {"source": "evidence_file", "media_type": "text/markdown; charset=utf-8"}
    last = ok(client.get(f"/api/clinical/documents/{ids['doc_bundle']}?offset={detail['total_chars'] - 4}",
                         headers=LOCAL))
    assert last["text"] == "TAIL" and last["next_offset"] is None
    pdf = ok(client.get(f"/api/clinical/documents/{ids['o_pdf_doc']}", headers=LOCAL))
    observations = {o["id"]: o for o in pdf["observations"]}
    assert set(observations) == {ids[k] for k in ("o_51", "o_55", "o_mg", "o_lt", "o_unv", "o_est")}
    lt = observations[ids["o_lt"]]
    assert (lt["qualifier"], lt["value_text"], lt["unit"], lt["quality_status"], lt["reference_text"]) == \
        ("<", "< 0.5", "mmol/L", "valid", "3.9-5.5 mmol/L")
    upload = ok(client.get(f"/api/clinical/documents/{ids['doc_upload']}", headers=LOCAL))
    accepted = upload["accepted_proposal"]
    assert accepted["revision"] == 1 and accepted["payload"]["document_type"] == "laboratory"
    assert [r["result_text"] for r in accepted["laboratory_results"]] == ["5.4", "5.0", "9.9"]
    assert upload["original"] == {"source": "intake_upload", "media_type": "application/pdf"}
    assert ok(client.get(f"/api/clinical/documents/{ids['doc_missing']}", headers=LOCAL))["original"] is None
    assert ok(client.get(f"/api/clinical/documents/{ids['doc_link']}", headers=LOCAL))["original"] is None
    error(client.get("/api/clinical/documents/999999", headers=LOCAL), 404, "document_not_found")


def test_originals(client, ids):
    upload = client.get(f"/api/clinical/documents/{ids['doc_upload']}/original", headers=LOCAL)
    assert upload.status_code == 200 and upload.content == b"%PDF-1.4 synthetic upload"
    assert upload.headers["content-type"] == "application/pdf"
    assert upload.headers["x-health-source-sha256"] == sha(b"%PDF-1.4 synthetic upload")
    assert upload.headers["x-health-original-source"] == "intake_upload"
    assert upload.headers["content-disposition"].startswith("inline;")
    bundle = client.get(f"/api/clinical/documents/{ids['doc_bundle']}/original", headers=READER | {})
    assert bundle.status_code == 404  # reader is bound to alex
    bundle = client.get(f"/api/clinical/documents/{ids['doc_bundle']}/original", headers=ADMIN)
    assert bundle.status_code == 200 and bundle.content == b"# Synthetic lab report A\nglucose values\n"
    assert bundle.headers["x-health-original-source"] == "evidence_file"
    assert bundle.headers["content-type"].startswith("text/markdown")
    # Stored upload bytes changed after filing: refused.
    error(client.get(f"/api/clinical/documents/{ids['doc_upload_tampered']}/original", headers=LOCAL), 409,
          "integrity_failed")
    # Evidence file changed on disk: refused; missing, symlinked or escaping: unavailable.
    error(client.get(f"/api/clinical/documents/{ids['doc_tampered']}/original", headers=LOCAL), 409,
          "integrity_failed")
    for key in ("doc_missing", "doc_link", "doc_escape"):
        error(client.get(f"/api/clinical/documents/{ids[key]}/original", headers=LOCAL), 404, "original_unavailable")


def test_originals_without_documents_dir(env, ids):
    settings = Settings.from_env({**env, "HEALTH_DOCUMENTS_DIR": ""})
    with TestClient(create_app(settings)) as other:
        error(other.get(f"/api/clinical/documents/{ids['doc_bundle']}/original", headers=LOCAL), 404,
              "original_unavailable")
        assert other.get(f"/api/clinical/documents/{ids['doc_upload']}/original", headers=LOCAL).status_code == 200


# ---- Overview -------------------------------------------------------------------------------

def test_overview_populated(client, ids):
    body = ok(client.get("/api/overview", headers=LOCAL))
    assert set(body) == {"subject", "quiet_phones", "clinical", "wellbeing"} and body["quiet_phones"] == []
    assert body["wellbeing"]["available"] is False
    assert set(body["wellbeing"]) == set(wellbeing_views.empty_overview()) | {"today"}
    labs = body["clinical"]["latest_labs"]
    assert {(lab["metric"], lab["unit"]) for lab in labs} == {(METRIC, "mmol/L"), (METRIC, "mg/dL")}
    latest = next(lab for lab in labs if lab["unit"] == "mmol/L")
    assert (latest["value_num"], latest["origin"], latest["date"]) == ("7.0", "estimated", "2024-06-10")
    assert all(lab["domain"] == "clinical" and lab["source"] == "reviewed_document" for lab in labs)
    documents = body["clinical"]["recent_documents"]
    assert 1 <= len(documents) <= 5 and all(d["domain"] == "clinical" and d["date"] for d in documents)
    assert ids["doc_deleted"] not in [d["document_id"] for d in documents]
    assert ok(client.get("/api/overview", headers=READER))["clinical"]["latest_labs"][0]["value_num"] == "4.4"


def test_overview_and_reads_on_empty_schema(fresh_db):
    with TestClient(create_app(Settings.from_env(fresh_db))) as other:
        assert ok(other.get("/api/overview", headers=LOCAL)) == {
            "subject": None, "quiet_phones": [], "clinical": {"latest_labs": [], "recent_documents": []},
            "wellbeing": wellbeing_views.empty_overview()}
        assert ok(other.get("/api/clinical/labs", headers=LOCAL)) == {"items": [], "assay_items": []}
        assert ok(other.get("/api/clinical/documents", headers=LOCAL))["items"] == []
        error(other.get("/api/clinical/documents/1", headers=LOCAL), 404, "document_not_found")


def test_overview_on_empty_subject(env, client):
    sql(env, "SELECT health.create_subject('empty', 'Empty', 'UTC', 'test')")
    body = ok(client.get("/api/overview?subject=empty", headers=ADMIN))
    assert (body["subject"], body["clinical"]) == ("empty", {"latest_labs": [], "recent_documents": []})
    assert body["wellbeing"]["available"] is False and set(body["wellbeing"]) == set(wellbeing_views.empty_overview())


# ---- Agent API against the database --------------------------------------------------------

AGENT = {"Authorization": "Bearer " + AGENT_TOKEN}


@pytest.fixture(scope="module")
def agent(env):
    settings = Settings.from_env({**env, "HEALTH_AGENT_ALLOWED_HOSTS": "testserver", "HEALTH_AGENT_RATE_LIMIT": "10000"})
    with TestClient(create_agent_app(settings)) as client:
        yield client


def data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_agent_ready_and_role(agent):
    assert data(agent.post("/v1/ready", headers=AGENT, json={})) == {"status": "ready"}


def test_agent_reads_default_subject(agent, ids):
    coverage = data(agent.post("/v1/coverage", headers=AGENT, json={}))
    assert coverage["total"] == 5 and not coverage["truncated"]
    history = data(agent.post("/v1/history", headers=AGENT, json={"metric": METRIC, "limit": 100}))
    assert ids["o_alex"] not in [r["id"] for r in history] and len(history) == 5
    assert all(r["citations"] for r in history)
    summary = data(agent.post("/v1/summary", headers=AGENT, json={"metric": METRIC}))
    assert {r["unit"]: r["count"] for r in summary} == {"mg/dL": 1, "mmol/L": 2}
    found = data(agent.post("/v1/documents", headers=AGENT, json={"query": "synthetic lab report", "limit": 5}))
    assert [d["document_id"] for d in found] == [ids["doc_bundle"]] and len(found[0]["snippet"]) == 1000
    deleted = data(agent.post("/v1/documents", headers=AGENT, json={"query": "Synthetic intake text", "limit": 20}))
    assert ids["doc_deleted"] not in [d["document_id"] for d in deleted]
    excerpt = data(agent.post("/v1/document", headers=AGENT, json={"document_id": ids["doc_bundle"], "limit": 10}))
    assert excerpt[0]["text"] == "# Syntheti" and excerpt[0]["next_offset"] == 10
    assert agent.post("/v1/document", headers=AGENT, json={"document_id": ids["doc_alex"]}).json() == \
        {"data": [], "empty": True}  # another subject's document
    assert agent.post("/v1/document", headers=AGENT, json={"document_id": ids["doc_deleted"]}).json()["empty"]
    assert data(agent.post("/v1/assays/history", headers=AGENT, json={})) == [{"canonical_metric": METRIC}]
    mapped = data(agent.post("/v1/assays/history", headers=AGENT, json={"metric": METRIC}))
    assert [r["id"] for r in mapped] == [ids["assay_result"]]


def test_agent_wellbeing_counts_each_observation_once(agent):
    summary = data(agent.post("/v1/wellbeing/summary", headers=AGENT, json={"metric": "heart_rate"}))
    assert len(summary) == 1
    row = summary[0]
    # Legacy joined provenance first: 3 samples, mean 66.67. Each observation counts once.
    assert (row["sample_count"], row["source_file_count"], row["minimum"], row["maximum"]) == (2, 2, "60", "80")
    assert row["arithmetic_sample_mean"].startswith("70")
    assert row["interpretation"] == "wellbeing_device_or_app_evidence_not_clinical_measurement"
    coverage = data(agent.post("/v1/wellbeing/coverage", headers=AGENT, json={}))
    assert [(r["metric"], r["sample_count"]) for r in coverage["items"]] == [("heart_rate", 2)]
    history = data(agent.post("/v1/wellbeing/history", headers=AGENT, json={"metric": "heart_rate"}))
    assert [r["value_num"] for r in history] == ["80", "60"] and len(history[1]["citations"]) == 2
    assert data(agent.post("/v1/history", headers=AGENT, json={"metric": "heart_rate"})) == []  # domains apart


def test_agent_subject_binding(env, ids):
    settings = Settings.from_env({**env, "HEALTH_AGENT_SUBJECT": "alex", "HEALTH_AGENT_ALLOWED_HOSTS": "testserver"})
    with TestClient(create_agent_app(settings)) as alex:
        history = data(alex.post("/v1/history", headers=AGENT, json={"metric": METRIC}))
        assert [r["id"] for r in history] == [ids["o_alex"]]
        assert data(alex.post("/v1/document", headers=AGENT, json={"document_id": ids["doc_alex"]}))[0]["text"]
        assert alex.post("/v1/document", headers=AGENT, json={"document_id": ids["doc_bundle"]}).json()["empty"]
    settings = Settings.from_env({**env, "HEALTH_AGENT_SUBJECT": "nobody", "HEALTH_AGENT_ALLOWED_HOSTS": "testserver"})
    with TestClient(create_agent_app(settings)) as nobody:
        response = nobody.post("/v1/coverage", headers=AGENT, json={})
        assert response.status_code == 503 and response.json() == {"error": "data_unavailable"}
        assert nobody.post("/v1/ready", headers=AGENT, json={}).status_code == 503


def test_agent_login_is_read_only(env):
    settings = Settings.from_env(env)
    from health_assist import db
    with db.connect(settings, "agent") as conn:
        assert conn.execute("SELECT current_user AS u").fetchone()["u"] == "health_agent"
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("CREATE TEMP TABLE x (y int)")
        conn.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT 1 FROM intake.documents LIMIT 1")


def test_agent_mcp_against_database(agent, ids):
    headers = {**AGENT, "Accept": "application/json, text/event-stream"}
    agent.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
    response = agent.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "wellbeing_summary", "arguments": {"metric": "heart_rate"}}})
    content = response.json()["result"]["structuredContent"]
    assert content["data"][0]["sample_count"] == 2
    response = agent.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "medical_read_document", "arguments": {"document_id": ids["doc_bundle"], "limit": 5}}})
    assert response.json()["result"]["structuredContent"]["data"][0]["text"] == "# Syn"


# ---- CLI ------------------------------------------------------------------------------------

def test_cli_clinical(env, ids):
    coverage = cli(env, "clinical", "coverage")
    assert coverage.returncode == 0, coverage.stderr
    assert METRIC in coverage.stdout and "Mapped intake lab results" in coverage.stdout
    history = cli(env, "clinical", "history", METRIC, "--limit", "10")
    assert history.returncode == 0 and "< 0.5" in history.stdout and "estimated" in history.stdout
    assert "mmol/l?" not in history.stdout
    assert "mmol/l?" in cli(env, "clinical", "history", METRIC, "--include-unverified").stdout
    as_json = json.loads(cli(env, "clinical", "history", METRIC, "--subject", "alex", "--json").stdout)
    assert [r["value_num"] for r in as_json["items"]] == ["4.4"]
    summary = cli(env, "clinical", "summary", METRIC)
    assert summary.returncode == 0 and "mg/dL" in summary.stdout and "not eligible" in summary.stdout
    bad = cli(env, "clinical", "history", METRIC, "--start", "2024-02-01", "--end", "2024-01-01")
    assert bad.returncode == 1 and "--start" in bad.stderr
    assert cli(env, "clinical", "coverage", "--subject", "nobody").returncode == 1


def test_cli_documents(env, ids):
    search = cli(env, "documents", "search", "--query", "synthetic lab report")
    assert search.returncode == 0, search.stderr
    assert "lab-a.md" in search.stdout and "deleted.pdf" not in search.stdout
    shown = cli(env, "documents", "show", str(ids["doc_bundle"]), "--limit", "30")
    assert shown.returncode == 0, shown.stderr
    assert "# Synthetic lab report A" in shown.stdout and "more: --offset 30" in shown.stdout
    assert "evidence_file" in shown.stdout and "Synthetic trust note." in shown.stdout
    missing = cli(env, "documents", "show", str(ids["doc_deleted"]))
    assert missing.returncode == 1 and "no such active document" in missing.stderr


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_cli_agent_serve_and_smoke(env):
    port = _free_port()
    agent_env = {**env, "HEALTH_AGENT_BIND_PORT": str(port), "HEALTH_AGENT_URL": f"http://127.0.0.1:{port}",
                 "HEALTH_AGENT_ALLOWED_HOSTS": f"127.0.0.1:{port}"}
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(agent_env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    server = subprocess.Popen([sys.executable, "-m", "health_assist", "agent", "serve"], env=environment,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        smoke = cli(agent_env, "agent", "smoke")
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr
        lines = smoke.stdout.strip().splitlines()
        assert json.loads(lines[-1])["status"] == "passed"
        assert sum(line.startswith("ok   mcp medical_") for line in lines) == 6
        assert AGENT_TOKEN not in smoke.stdout and "Synthetic" not in smoke.stdout and "5.1" not in smoke.stdout
        wrong = cli({**agent_env, "HEALTH_AGENT_URL": f"http://127.0.0.1:{_free_port()}"}, "agent", "smoke")
        assert wrong.returncode == 1
    finally:
        server.terminate()
        server.wait(timeout=10)
