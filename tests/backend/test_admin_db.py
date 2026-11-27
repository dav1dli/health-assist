"""Admin slice against the throwaway database (synthetic data only).

One database per module, migrated once (001 + 002). Principals (all synthetic):

| Identity             | Role   | Subject |
|----------------------|--------|---------|
| local admin          | admin  | all     |
| admin@example.com    | admin  | all     |
| user@example.com     | user   | alex    |
| reader@example.com   | reader | alex    |
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid

import psycopg
import pytest
from conftest import (HAS_TEST_DB, ROOT, cli, create_test_database, drop_test_database, google_headers,
                      local_headers, make_base_env, make_secrets_dir, superuser)
from fastapi.testclient import TestClient

from health_assist import migrate
from health_assist.config import Settings
from health_assist.web import create_app

pytestmark = pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")

LOCAL = local_headers()
ADMIN = google_headers("admin@example.com")
USER = google_headers("user@example.com")
WORKER_LOCK = 72419304


def sql(env, query, params=()):
    with superuser(env["HEALTH_DB_NAME"]) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else None


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("admin") / "s")))
    try:
        result = cli(environment, "db", "migrate")
        assert result.returncode == 0, result.stderr
        for key in ("alex", "good", "broken"):
            sql(environment, "SELECT health.create_subject(%s, 'Synthetic', 'UTC', 'test')", (key,))
        for email, role, subject in (("admin@example.com", "admin", None), ("user@example.com", "user", "alex"),
                                     ("reader@example.com", "reader", "alex")):
            sql(environment, "SELECT access.create_principal('google', %s, %s, %s, 'test')", (email, role, subject))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def client(env):
    settings = Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000",
                                  "HEALTH_PRINCIPAL_CACHE_SECONDS": "60"})
    with TestClient(create_app(settings)) as client:
        yield client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"] == code, response.text


# ---- Synthetic data -------------------------------------------------------------------------

def seed_observation(env, subject, *, provenance=True, start_at=None, timezone=None, unit="mg/dL",
                     precision="day", domain="clinical"):
    token = uuid.uuid4().hex
    file_id = sql(env, "INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind, evidence_domain, "
                       "ingest_source) VALUES (%s, %s, %s, 10, 'lab report', %s, %s) RETURNING id",
                  (subject, f"bundle/{token}.json", sha(token.encode()), domain,
                   "reviewed_medical" if domain == "clinical" else "huawei_health_export"))[0][0]
    record_id = sql(env, "INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, "
                         "type_code, collection_date, time_precision, payload) VALUES (%s, %s, 'r1', %s, "
                         "'laboratory.result', '2024-01-02', 'day', '{}') RETURNING id",
                    (subject, file_id, sha(b"r" + token.encode())))[0][0]
    obs_id = sql(env, "INSERT INTO health.observations (subject_key, semantic_key, metric, value_num, unit, raw_unit, "
                      "unit_status, origin, quality_status, collection_date, start_at, timezone_name, time_precision, "
                      "evidence_domain, ingest_source) VALUES (%s, %s, 'lab.synthetic.value', 5.5, %s, %s, "
                      "'confirmed', 'clinical', 'valid', '2024-01-02', %s, %s, %s, %s, %s) RETURNING id",
                 (subject, sha(b"o" + token.encode()), unit, unit, start_at, timezone, precision, domain,
                  "reviewed_medical" if domain == "clinical" else "huawei_health_export"))[0][0]
    if provenance:
        sql(env, "INSERT INTO health.observation_sources (observation_id, record_id, subject_key) VALUES (%s, %s, %s)",
            (obs_id, record_id, subject))
    return {"file_id": file_id, "record_id": record_id, "observation_id": obs_id}


def seed_upload(env, subject, *, filename="report.pdf", filed=True, accepted=True, kind="laboratory",
                title="Synthetic lab", document_date="2024-03-01", decision=None, proposal=True):
    upload_id = uuid.uuid4()
    original = b"%PDF-1.4 synthetic " + upload_id.bytes
    source = sha(original)
    sql(env, "INSERT INTO intake.documents (id, subject_key, sha256, filename, media_type, original, pages, "
             "extraction_method) VALUES (%s, %s, %s, %s, 'application/pdf', %s, '[\"page one\"]', 'pdf_text')",
        (upload_id, subject, source, filename, original))
    out = {"upload_id": upload_id, "original": original, "sha256": source, "filename": filename,
           "proposal_sha256": None, "document_id": None, "source_file_id": None}
    if proposal:
        payload = {"document_type": kind, "title": title, "document_date": document_date, "clarifications": []}
        out["proposal_sha256"] = sha(json.dumps(payload, sort_keys=True).encode())
        sql(env, "INSERT INTO intake.proposals (document_id, revision, subject_key, sha256, payload) "
                 "VALUES (%s, 1, %s, %s, %s)", (upload_id, subject, out["proposal_sha256"], json.dumps(payload)))
    if decision or accepted:
        decision_id = sql(env, "INSERT INTO intake.decisions (document_id, revision, subject_key, proposal_sha256, "
                               "decision, reviewer, reason) VALUES (%s, 1, %s, %s, %s, 'local:test', 'synthetic') "
                               "RETURNING id",
                          (upload_id, subject, out["proposal_sha256"], decision or "accept"))[0][0]
    if filed:
        out["source_file_id"] = sql(env, "INSERT INTO health.source_files (subject_key, path, sha256, bytes, kind) "
                                         "VALUES (%s, %s, %s, %s, 'laboratory') RETURNING id",
                                    (subject, f"intake/{source}.pdf", source, len(original)))[0][0]
        out["document_id"] = sql(env, "INSERT INTO health.documents (subject_key, source_file_id, kind, content, "
                                      "trust_note) VALUES (%s, %s, 'laboratory', 'synthetic text', 'synthetic') "
                                      "RETURNING id", (subject, out["source_file_id"]))[0][0]
        if accepted:
            sql(env, "INSERT INTO health.accepted_intakes (document_id, subject_key, revision, proposal_sha256, "
                     "source_file_id, decision_id, payload) VALUES (%s, %s, 1, %s, %s, %s, '{}')",
                (upload_id, subject, out["proposal_sha256"], out["source_file_id"], decision_id))
    return out


def seed_bundle_document(env, subject):
    ids = seed_observation(env, subject)
    return sql(env, "INSERT INTO health.documents (subject_key, source_file_id, kind, content, trust_note) "
                    "VALUES (%s, %s, 'laboratory', 'synthetic', 'synthetic') RETURNING id",
               (subject, ids["file_id"]))[0][0]


def clear_queue(env):
    for (job_id,) in sql(env, "SELECT id FROM ops.jobs WHERE state = 'queued'"):
        sql(env, "SELECT ops.cancel_job(%s, 'test', 'test cleanup')", (job_id,))
    sql(env, "SELECT ops.recover_interrupted_jobs('test')")


def request(client, kind, subject=None, params=None, request_id=None, reason="synthetic request", headers=LOCAL):
    query = f"?subject={subject}" if subject else ""
    return client.post(f"/api/admin/jobs{query}", headers=headers, json={
        "kind": kind, "params": params or {}, "reason": reason, "confirmed": True,
        "request_id": str(request_id or uuid.uuid4())})


# ---- Operations -----------------------------------------------------------------------------

def test_system_status(env, client):
    body = ok(client.get("/api/admin/system-status", headers=ADMIN))
    assert body["database"]["state"] == "ok"
    versions = [f.version for f in migrate.discover(ROOT / "src" / "db" / "schema")]
    assert body["database"]["schema_version"] == versions[-1] and body["database"]["server_version"]
    assert body["migrations"] == {"applied": versions, "pending": [], "changed": [], "unknown": []}
    assert body["jobs"]["worker_running"] is False and body["jobs"]["queue_limit"] == 4
    assert body["backup"]["status"] in ("never", "ok", "failed") and "note" not in body["backup"]
    with superuser(env["HEALTH_DB_NAME"]) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (WORKER_LOCK,))
        assert ok(client.get("/api/admin/system-status", headers=LOCAL))["jobs"]["worker_running"] is True


def test_job_request_is_idempotent_and_conflicts(env, client):
    clear_queue(env)
    request_id = uuid.uuid4()
    first = ok(request(client, "database_check", request_id=request_id), 202)
    assert first["state"] == "queued" and first["requested_by"] == "local:admin" and first["subject_key"] is None
    again = ok(request(client, "database_check", request_id=request_id), 200)
    assert again["id"] == first["id"]
    error(request(client, "database_check", request_id=request_id, reason="another reason"), 409, "request_conflict")
    error(request(client, "validate_clinical", params={"x": 1}), 400, "invalid_job_request")
    error(request(client, "validate_clinical", subject="nobody"), 404, "subject_not_found")
    events = ok(client.get(f"/api/admin/jobs/{first['id']}", headers=LOCAL))["events"]
    assert [e["event"] for e in events] == ["queued"]
    clear_queue(env)


def test_queue_full_and_cancel_rules(env, client):
    clear_queue(env)
    jobs = [ok(request(client, "database_check"), 202) for _ in range(4)]
    error(request(client, "database_check"), 409, "queue_full")
    cancelled = ok(client.post(f"/api/admin/jobs/{jobs[0]['id']}/cancel", headers=ADMIN,
                               json={"reason": "requested twice"}))
    assert cancelled["state"] == "cancelled"
    error(client.post(f"/api/admin/jobs/{jobs[0]['id']}/cancel", headers=ADMIN, json={"reason": "again please"}),
          409, "job_not_cancellable")
    error(client.post(f"/api/admin/jobs/{uuid.uuid4()}/cancel", headers=ADMIN, json={"reason": "unknown job"}),
          404, "job_not_found")
    sql(env, "SELECT ops.start_next_job('test', %s)", (jobs[1]["id"],))  # now running
    error(client.post(f"/api/admin/jobs/{jobs[1]['id']}/cancel", headers=ADMIN, json={"reason": "too late now"}),
          409, "job_not_cancellable")
    detail = ok(client.get(f"/api/admin/jobs/{jobs[0]['id']}", headers=LOCAL))
    assert [(e["event"], e["actor"]) for e in detail["events"]] == [("queued", "local:admin"),
                                                                    ("cancelled", "google:admin@example.com")]
    page = ok(client.get("/api/admin/jobs?limit=2", headers=LOCAL))
    assert len(page["items"]) == 2 and page["next_cursor"] == page["items"][1]["id"]
    older = ok(client.get(f"/api/admin/jobs?limit=2&before={page['next_cursor']}", headers=LOCAL))
    assert not {j["id"] for j in older["items"]} & {j["id"] for j in page["items"]}
    clear_queue(env)


def run_next(env, *extra):
    return cli(env, "jobs", "run-next", *extra)


def test_worker_runs_jobs_and_records_results(env, client):
    clear_queue(env)
    seed_observation(env, "good")
    check = ok(request(client, "database_check"), 202)
    result = run_next(env)
    assert result.returncode == 0 and "succeeded" in result.stdout, result.stdout + result.stderr
    detail = ok(client.get(f"/api/admin/jobs/{check['id']}", headers=LOCAL))
    assert detail["job"]["state"] == "succeeded" and detail["job"]["error_code"] is None
    assert detail["result"]["result"]["database_state"] == "ok"
    assert detail["result"]["result"]["login"] == "health_stats_writer"
    assert detail["result"]["result"]["counts"]["subjects"] >= 4
    assert [e["event"] for e in detail["events"]] == ["queued", "running", "succeeded"]
    assert detail["events"][1]["actor"].startswith("worker:")

    good = ok(request(client, "validate_clinical", subject="good"), 202)
    assert run_next(env).returncode == 0
    report = ok(client.get(f"/api/admin/jobs/{good['id']}", headers=LOCAL))["result"]["result"]
    assert report["status"] == "passed" and report["subject"] == "good" and report["counts"]["clinical_observations"] >= 1

    refresh = ok(request(client, "refresh_wellbeing", params={"metric": "all"}), 202)
    assert refresh["subject_key"] == "default"
    assert run_next(env).returncode == 0
    detail = ok(client.get(f"/api/admin/jobs/{refresh['id']}", headers=LOCAL))
    assert (detail["job"]["state"], detail["job"]["error_code"]) == ("succeeded", None)
    assert set(detail["result"]["result"]["metrics"]) == {"sleep", "weight", "blood_pressure", "heart_rate", "spo2"}
    result = run_next(env)
    assert result.returncode == 0 and "idle" in result.stdout


def test_interrupted_job_is_recovered_and_busy_worker_refused(env, client):
    clear_queue(env)
    job = ok(request(client, "database_check"), 202)
    sql(env, "SELECT ops.start_next_job('crashed-worker', %s)", (job["id"],))  # left running by a crash
    with superuser(env["HEALTH_DB_NAME"]) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (WORKER_LOCK,))
        busy = run_next(env)
        assert busy.returncode == 1 and "busy" in busy.stdout
        assert ok(client.get(f"/api/admin/jobs/{job['id']}", headers=LOCAL))["job"]["state"] == "running"
    result = run_next(env)
    assert result.returncode == 0 and "recovered 1" in result.stdout, result.stdout
    detail = ok(client.get(f"/api/admin/jobs/{job['id']}", headers=LOCAL))
    assert (detail["job"]["state"], detail["job"]["error_code"]) == ("failed", "worker_interrupted")


def test_worker_loop_stops_on_sigterm(env, client):
    clear_queue(env)
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    process = subprocess.Popen([sys.executable, "-m", "health_assist", "jobs", "worker", "--poll-seconds", "0.2"],
                               env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        job = ok(request(client, "database_check"), 202)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = ok(client.get(f"/api/admin/jobs/{job['id']}", headers=LOCAL))["job"]["state"]
            if state == "succeeded":
                break
            time.sleep(0.2)
        assert state == "succeeded"
        assert ok(client.get("/api/admin/system-status", headers=LOCAL))["jobs"]["worker_running"] is True
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0, err
    assert "worker stopped" in out and f"job {job['id']} database_check: succeeded" in out


# ---- Validation -----------------------------------------------------------------------------

def test_validate_clinical_good_and_broken(env, client):
    clear_queue(env)
    seed_observation(env, "good")
    seed_observation(env, "good", domain="wellbeing", precision="second", start_at="2024-01-02T10:00:00Z",
                     timezone="+0100")
    seed_upload(env, "good")
    passed = cli(env, "db", "check", "--subject", "good")
    assert passed.returncode == 0 and "PASSED" in passed.stdout, passed.stdout + passed.stderr

    no_provenance = seed_observation(env, "broken", provenance=False)["observation_id"]
    seed_observation(env, "broken", start_at="2024-01-02T10:00:00Z", timezone="+0100", precision="minute")
    seed_observation(env, "broken", unit=None)
    upload = seed_upload(env, "broken")
    sql(env, "INSERT INTO health.document_deletions (document_id, subject_key, filed_document_id, source_file_id, "
             "source_sha256, deleted_by, reason) VALUES (%s, 'broken', %s, %s, %s, 'local:test', 'synthetic')",
        (upload["upload_id"], upload["document_id"], upload["source_file_id"], "0" * 64))
    failed = cli(env, "db", "check", "--subject", "broken", "--json")
    assert failed.returncode == 1, failed.stderr
    report = json.loads(failed.stdout)
    assert set(report["failed_checks"]) == {"observation_provenance", "clinical_reviewed_no_instants",
                                            "exact_observations_unit", "deletion_receipts"}
    provenance = next(c for c in report["checks"] if c["name"] == "observation_provenance")
    assert provenance["violations"] == 1 and provenance["example_ids"] == [no_provenance]
    assert cli(env, "db", "check").returncode == 1  # all subjects include the broken one

    job = ok(request(client, "validate_clinical", subject="broken"), 202)
    assert run_next(env).returncode == 1
    detail = ok(client.get(f"/api/admin/jobs/{job['id']}", headers=LOCAL))
    assert (detail["job"]["state"], detail["job"]["error_code"]) == ("failed", "validation_failed")
    assert "observation_provenance" in detail["result"]["result"]["failed_checks"]


# ---- Document deletion ----------------------------------------------------------------------

def plan_body(plan, **changes):
    body = {"source_sha256": plan["source_sha256"], "revision": plan["revision"],
            "proposal_sha256": plan["proposal_sha256"], "accepted": plan["accepted"], "filename": plan["filename"],
            "reason": "uploaded twice by mistake", "confirmed": True}
    body.update(changes)
    return body


def test_deletion_plan_and_delete(env, client):
    upload = seed_upload(env, "alex", filename="lab-2024.pdf")
    doc = upload["document_id"]
    url = f"/api/admin/documents/{doc}"
    error(client.get(f"{url}/deletion", headers=ADMIN), 404, "document_not_found")  # default subject: not there
    plan = ok(client.get(f"{url}/deletion?subject=alex", headers=ADMIN))
    assert plan["can_delete"] is True and plan["protected_reason"] is None
    assert (plan["filename"], plan["revision"], plan["accepted"]) == ("lab-2024.pdf", 1, True)
    assert plan["source_sha256"] == upload["sha256"] and plan["affected_mapped_results"] == 0

    error(client.post(f"{url}/delete?subject=alex", headers=ADMIN, json=plan_body(plan, filename="lab-2024.PDF")),
          400, "filename_mismatch")
    error(client.post(f"{url}/delete?subject=alex", headers=ADMIN, json=plan_body(plan, revision=2)),
          409, "deletion_conflict")
    error(client.post(f"{url}/delete", headers=ADMIN, json=plan_body(plan)), 404, "document_not_found")
    error(client.post(f"{url}/delete?subject=alex", headers=USER, json=plan_body(plan)), 403, "forbidden")
    assert sql(env, "SELECT count(*) FROM health.document_deletions WHERE filed_document_id = %s", (doc,))[0][0] == 0

    done = ok(client.post(f"{url}/delete?subject=alex", headers=ADMIN, json=plan_body(plan)))
    assert done == {"document_id": doc, "deleted": True, "deletion_mode": "remove_from_active_library_retain_audit"}
    receipt = sql(env, "SELECT deleted_by, reason, source_sha256 FROM health.document_deletions "
                       "WHERE filed_document_id = %s", (doc,))
    assert receipt == [("google:admin@example.com", "uploaded twice by mistake", upload["sha256"])]
    error(client.get(f"{url}/deletion?subject=alex", headers=ADMIN), 404, "document_not_found")
    error(client.get(f"/api/admin/intake/documents/{upload['upload_id']}?subject=alex", headers=ADMIN),
          410, "document_deleted")


def test_protected_documents_are_refused(env, client):
    bundle_doc = seed_bundle_document(env, "alex")
    plan = ok(client.get(f"/api/admin/documents/{bundle_doc}/deletion?subject=alex", headers=LOCAL))
    assert (plan["can_delete"], plan["protected_reason"]) == (False, "not_intake_upload")
    response = client.post(f"/api/admin/documents/{bundle_doc}/delete?subject=alex", headers=LOCAL,
                           json=plan_body(plan))
    error(response, 409, "document_protected")
    assert response.json()["protected_reason"] == "not_intake_upload"

    upload = seed_upload(env, "alex")
    sql(env, "INSERT INTO health.source_records (subject_key, source_file_id, record_key, record_hash, type_code, "
             "time_precision, payload) VALUES ('alex', %s, 'r1', %s, 'laboratory.result', 'day', '{}')",
        (upload["source_file_id"], "a" * 64))
    plan = ok(client.get(f"/api/admin/documents/{upload['document_id']}/deletion?subject=alex", headers=LOCAL))
    assert plan["protected_reason"] == "has_source_records"
    error(client.post(f"/api/admin/documents/{upload['document_id']}/delete?subject=alex", headers=LOCAL,
                      json=plan_body(plan)), 409, "document_protected")
    assert sql(env, "SELECT count(*) FROM health.document_deletions WHERE filed_document_id IN (%s, %s)",
               (bundle_doc, upload["document_id"]))[0][0] == 0


def test_documents_cli(env):
    upload = seed_upload(env, "alex", filename="cli-report.pdf")
    doc = str(upload["document_id"])
    plan = cli(env, "documents", "deletion-plan", doc, "--subject", "alex")
    assert plan.returncode == 0 and "cli-report.pdf" in plan.stdout and "can delete:" in plan.stdout
    assert cli(env, "documents", "deletion-plan", doc).returncode == 1  # default subject
    wrong = cli(env, "documents", "delete", doc, "--subject", "alex", "--filename", "other.pdf",
                "--reason", "synthetic cleanup", "--yes")
    assert wrong.returncode == 1 and "does not match" in wrong.stderr
    assert cli(env, "documents", "delete", doc, "--subject", "alex", "--filename", "cli-report.pdf",
               "--reason", "synthetic cleanup").returncode == 1  # no --yes
    done = cli(env, "documents", "delete", doc, "--subject", "alex", "--filename", "cli-report.pdf",
               "--reason", "synthetic cleanup", "--yes")
    assert done.returncode == 0, done.stderr
    assert sql(env, "SELECT deleted_by FROM health.document_deletions WHERE filed_document_id = %s",
               (upload["document_id"],))[0][0].startswith("local:")


# ---- Access ---------------------------------------------------------------------------------

def test_principals_crud_audit_and_cache(env, client):
    newcomer = google_headers("newcomer@example.com")
    assert ok(client.get("/api/me", headers=newcomer))["role"] is None
    created = ok(client.post("/api/admin/access/principals", headers=ADMIN,
                             json={"identity": "Newcomer@Example.com", "role": "reader", "subject_key": "alex"}), 201)
    assert (created["identity"], created["role"], created["subject_key"], created["enabled"]) == \
        ("newcomer@example.com", "reader", "alex", True)
    assert created["created_by"] == "google:admin@example.com"
    assert ok(client.get("/api/me", headers=newcomer))["role"] == "reader"  # cache cleared on change
    error(client.post("/api/admin/access/principals", headers=ADMIN,
                      json={"identity": "newcomer@example.com", "role": "reader", "subject_key": "alex"}),
          409, "principal_exists")
    error(client.post("/api/admin/access/principals", headers=ADMIN,
                      json={"identity": "x@example.com", "role": "admin", "subject_key": "alex"}),
          400, "invalid_principal")
    error(client.post("/api/admin/access/principals", headers=ADMIN,
                      json={"identity": "x@example.com", "role": "user", "subject_key": "nobody"}),
          404, "subject_not_found")

    pid = created["id"]
    changed = ok(client.patch(f"/api/admin/access/principals/{pid}", headers=ADMIN, json={"role": "admin"}))
    assert (changed["role"], changed["subject_key"]) == ("admin", None)
    error(client.patch(f"/api/admin/access/principals/{pid}", headers=ADMIN, json={"role": "user"}),
          400, "invalid_principal")
    ok(client.patch(f"/api/admin/access/principals/{pid}", headers=ADMIN,
                    json={"role": "user", "subject_key": "good"}))
    assert ok(client.get("/api/me", headers=newcomer))["subject"] == "good"
    ok(client.patch(f"/api/admin/access/principals/{pid}", headers=LOCAL, json={"enabled": False}))
    assert ok(client.get("/api/me", headers=newcomer))["role"] is None
    error(client.patch("/api/admin/access/principals/999999", headers=ADMIN, json={"enabled": True}),
          404, "principal_not_found")
    admin_id = sql(env, "SELECT id FROM access.principals WHERE identity = 'admin@example.com'")[0][0]
    error(client.patch(f"/api/admin/access/principals/{admin_id}", headers=ADMIN, json={"enabled": False}),
          409, "own_principal")

    listed = ok(client.get("/api/admin/access/principals?include_disabled=false", headers=ADMIN))["items"]
    assert "newcomer@example.com" not in {p["identity"] for p in listed}
    events = ok(client.get(f"/api/admin/access/events?principal={pid}", headers=ADMIN))["items"]
    assert [(e["event"], e["role"], e["subject_key"], e["enabled"]) for e in events] == [
        ("updated", "user", "good", False), ("updated", "user", "good", True), ("updated", "admin", None, True),
        ("created", "reader", "alex", True)]
    assert events[0]["actor"] == "local:admin" and events[-1]["actor"] == "google:admin@example.com"
    shown = cli(env, "access", "events", "--email", "newcomer@example.com")
    assert shown.returncode == 0 and shown.stdout.count("newcomer@example.com") == 4


def test_subject_administration(env, client):
    created = ok(client.post("/api/admin/subjects", headers=ADMIN,
                             json={"subject_key": "sam", "display_name": "Sam", "home_timezone": "Europe/Berlin"}), 201)
    assert (created["is_default"], created["created_by"]) == (False, "google:admin@example.com")
    error(client.post("/api/admin/subjects", headers=ADMIN, json={"subject_key": "sam", "display_name": "Again"}),
          409, "subject_exists")
    error(client.post("/api/admin/subjects", headers=ADMIN,
                      json={"subject_key": "tz", "display_name": "T", "home_timezone": "Not/AZone"}),
          400, "invalid_subject")
    error(client.post("/api/admin/subjects", headers=ADMIN, json={"subject_key": "Bad Key", "display_name": "X"}),
          422, "invalid_request")
    changed = ok(client.patch("/api/admin/subjects/sam", headers=ADMIN, json={"display_name": "Sam Renamed"}))
    assert (changed["display_name"], changed["home_timezone"]) == ("Sam Renamed", "Europe/Berlin")
    error(client.patch("/api/admin/subjects/nobody", headers=ADMIN, json={"display_name": "X"}),
          404, "subject_not_found")
    error(client.patch("/api/admin/subjects/sam", headers=ADMIN, json={"home_timezone": "Mars/Base"}),
          400, "invalid_subject")
    try:
        assert ok(client.post("/api/admin/subjects/sam/default", headers=ADMIN, json={}))["is_default"] is True
        assert ok(client.get("/api/me", headers=ADMIN))["subject"] == "sam"
    finally:
        ok(client.post("/api/admin/subjects/default/default", headers=LOCAL, json={}))
    error(client.post("/api/admin/subjects/nobody/default", headers=ADMIN, json={}), 404, "subject_not_found")


# ---- Intake ---------------------------------------------------------------------------------

def test_intake_queue_detail_and_original(env, client):
    pending = seed_upload(env, "good", filename="pending-lab.pdf", filed=False, accepted=False,
                          document_date="2024-05-02")
    deferred = seed_upload(env, "good", filename="deferred.pdf", filed=False, accepted=False, decision="defer",
                           kind="prescription", document_date="2024-04-01")
    seed_upload(env, "good", filename="rejected.pdf", filed=False, accepted=False, decision="reject")
    draft = seed_upload(env, "good", filename="draft.pdf", filed=False, accepted=False, proposal=False)
    accepted = seed_upload(env, "good", filename="accepted.pdf")

    items = ok(client.get("/api/admin/intake/queue?subject=good", headers=ADMIN))["items"]
    by_name = {i["filename"]: i["status"] for i in items}
    # Accepted (incl. earlier filed uploads of this subject), rejected and deleted uploads are not queued.
    assert by_name == {"pending-lab.pdf": "pending", "deferred.pdf": "needs_review", "draft.pdf": "awaiting_draft"}
    kinds = ok(client.get("/api/admin/intake/queue?subject=good&kind=prescription", headers=ADMIN))["items"]
    assert [i["filename"] for i in kinds] == ["deferred.pdf"]
    found = ok(client.get("/api/admin/intake/queue?subject=good&query=PENDING", headers=ADMIN))["items"]
    assert [i["filename"] for i in found] == ["pending-lab.pdf"]
    dated = ok(client.get("/api/admin/intake/queue?subject=good&start=2024-05-01&end=2024-05-31",
                          headers=ADMIN))["items"]
    assert "pending-lab.pdf" in [i["filename"] for i in dated] and "deferred.pdf" not in [i["filename"] for i in dated]
    error(client.get("/api/admin/intake/queue?subject=good&start=2024-06-01&end=2024-05-01", headers=ADMIN),
          400, "invalid_filter")

    detail = ok(client.get(f"/api/admin/intake/documents/{deferred['upload_id']}?subject=good", headers=ADMIN))
    assert detail["original_verified"] is True and detail["page_count"] == 1
    assert detail["proposal"]["revision"] == 1 and detail["proposal"]["hash_verified"] is False
    assert [d["decision"] for d in detail["decisions"]] == ["defer"] and detail["accepted"] is None
    assert ok(client.get(f"/api/admin/intake/documents/{accepted['upload_id']}?subject=good",
                         headers=ADMIN))["accepted"]["revision"] == 1
    error(client.get(f"/api/admin/intake/documents/{pending['upload_id']}", headers=ADMIN), 404, "document_not_found")

    original = client.get(f"/api/admin/intake/documents/{pending['upload_id']}/original?subject=good", headers=ADMIN)
    assert original.status_code == 200 and original.content == pending["original"]
    assert original.headers["content-type"] == "application/pdf"
    assert original.headers["content-disposition"] == "inline; filename*=UTF-8''pending-lab.pdf"

    sql(env, "UPDATE intake.documents SET original = %s WHERE id = %s", (b"tampered bytes", draft["upload_id"]))
    for suffix in ("", "/original"):
        error(client.get(f"/api/admin/intake/documents/{draft['upload_id']}{suffix}?subject=good", headers=ADMIN),
              409, "integrity_failed")
    shown = cli(env, "intake", "show", str(draft["upload_id"]), "--subject", "good")
    assert shown.returncode == 1 and "integrity" in shown.stderr

    listing = cli(env, "intake", "list", "--subject", "good")
    assert listing.returncode == 0 and "pending-lab.pdf" in listing.stdout and "accepted.pdf" not in listing.stdout
    shown = cli(env, "intake", "show", str(deferred["upload_id"]), "--subject", "good")
    assert shown.returncode == 0 and "defer by local:test" in shown.stdout
    assert json.loads(cli(env, "intake", "show", str(deferred["upload_id"]), "--subject", "good",
                          "--json").stdout)["proposal"]["payload"]["document_type"] == "prescription"


def test_legacy_decision_paths_are_404(env, client):
    upload = seed_upload(env, "default", filed=False, accepted=False)
    for path in (f"/api/review/documents/{upload['upload_id']}/decision",
                 f"/api/admin/intake/documents/{upload['upload_id']}/decision"):
        error(client.post(path, headers=LOCAL, json={"decision": "accept"}), 404, "not_found")
    assert sql(env, "SELECT count(*) FROM intake.decisions WHERE document_id = %s", (upload["upload_id"],))[0][0] == 0


# ---- Jobs CLI -------------------------------------------------------------------------------

def test_jobs_cli(env):
    clear_queue(env)
    request_id = str(uuid.uuid4())
    queued = cli(env, "jobs", "request", "database_check", "--reason", "cli synthetic", "--request-id", request_id)
    assert queued.returncode == 0 and "queued" in queued.stdout, queued.stderr
    again = cli(env, "jobs", "request", "database_check", "--reason", "cli synthetic", "--request-id", request_id)
    assert again.returncode == 0 and "already requested" in again.stdout
    assert cli(env, "jobs", "request", "database_check", "--subject", "alex", "--reason", "cli synthetic").returncode == 1
    assert request_id in cli(env, "jobs", "list").stdout
    other = cli(env, "jobs", "request", "validate_clinical", "--subject", "good", "--reason", "cli synthetic")
    other_id = other.stdout.split()[6]  # first column of the job row after the header
    cancelled = cli(env, "jobs", "cancel", other_id, "--reason", "not needed now")
    assert cancelled.returncode == 0 and "cancelled" in cancelled.stdout
    assert cli(env, "jobs", "cancel", other_id, "--reason", "not needed now").returncode == 1
    assert cli(env, "jobs", "run-next", "--job-id", request_id).returncode == 0
    shown = cli(env, "jobs", "show", request_id)
    assert shown.returncode == 0 and "succeeded" in shown.stdout and '"database_state": "ok"' in shown.stdout
    assert cli(env, "jobs", "show", str(uuid.uuid4())).returncode == 1
    assert sql(env, "SELECT requested_by FROM ops.jobs WHERE id = %s", (request_id,))[0][0].startswith("local:")


def test_schema_002_objects(env):
    with pytest.raises(psycopg.errors.CheckViolation):
        sql(env, "UPDATE ops.jobs SET state = 'failed', error_code = 'made_up' WHERE id = "
                 "(SELECT id FROM ops.jobs LIMIT 1)")
    grants = sql(env, "SELECT has_function_privilege('health_web_write', 'ops.record_job_result(uuid, jsonb, text)', "
                      "'EXECUTE'), has_function_privilege('health_stats_writer', "
                      "'ops.record_job_result(uuid, jsonb, text)', 'EXECUTE'), "
                      "has_column_privilege('health_stats_writer', 'intake.documents', 'original', 'SELECT'), "
                      "has_column_privilege('health_stats_writer', 'intake.documents', 'sha256', 'SELECT')")
    assert grants == [(False, True, False, True)]
