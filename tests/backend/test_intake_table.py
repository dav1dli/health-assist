"""Draft from a table: a lab history table (tests as rows, dates as columns) read into lab
lines, then end to end from an imported Markdown transcription to Clinical stats. Synthetic data.
"""

from __future__ import annotations

import json
import shutil

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, make_base_env,
                      make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient
from test_clinical_db import Seed

from health_assist import jobs
from health_assist.config import Settings
from health_assist.intake import model
from health_assist.intake.table import parse_date, proposal, read_table
from health_assist.web import create_app

HEADER = ("Test / source label | Displayed reference | Unit | 31.10.2019 | 30.04.2020 | 04.05.2022 | 26.08.2022 | "
          "11.01.2023 | 17.06.2024 | 30.10.2025 | 30.01.2026 | 01.10.2026 |")
HBA1C = "Hba1C  |  < 6.5 |   % |   -- |   6.2 (+) |   6.4 (+) |   6.2 (+) |   -- |   6.4 (+) |   -- |   6.2 (+) |   6.2 (+) |"
LDL = "LDL-Cholesterin | < 116 | mg/dl | 130 | -- | 128 | -- | -- | 120 | -- | -- | 99 |"
URINE = "Urin-Status | negativ | | negativ | -- | | | | | | | |"
DOCUMENT = f"""# Synthetic blood test history

Explanations of the results; the values below are invented.

## Complete Combined Table

{HEADER}
---|---|---|---|---|---|---|---|---|---|---|---|
{HBA1C}
{LDL}
{URINE}

More explanations follow. HbA1c | 9.9 | % | not a table row of the history.
"""


def test_dates():
    assert parse_date("01.10.2026").isoformat() == "2026-10-01"
    assert parse_date("31.10.19").isoformat() == "2019-10-31"
    assert parse_date("2019-10-31").isoformat() == "2019-10-31"
    assert parse_date("31.02.2020") is None and parse_date("10/2019") is None and parse_date("Unit") is None


def test_reads_the_history_table():
    table = read_table([DOCUMENT], "complete combined table")
    assert table["found"] and table["page"] == 1
    assert table["columns"]["unit"] == "Unit" and table["columns"]["reference"] == "Displayed reference"
    assert table["columns"]["dates"][0] == "2019-10-31" and table["columns"]["dates"][-1] == "2026-10-01"
    hba1c = [line for line in table["lines"] if line["test_name"] == "Hba1C"]
    assert [(l["collection_date"], l["result_text"]) for l in hba1c] == [
        ("2020-04-30", "6.2"), ("2022-05-04", "6.4"), ("2022-08-26", "6.2"), ("2024-06-17", "6.4"),
        ("2026-01-30", "6.2"), ("2026-10-01", "6.2")]
    assert all(l["source_text"] == HBA1C and l["unit"] == "%" and l["reference_text"] == "< 6.5" for l in hba1c)
    assert hba1c[0]["uncertainties"] == ["printed “6.2 (+)”; marker removed, meaning unknown"]
    ldl = [line for line in table["lines"] if line["test_name"] == "LDL-Cholesterin"]
    assert [l["result_text"] for l in ldl] == ["130", "128", "120", "99"] and ldl[0]["uncertainties"] == []
    urine = [line for line in table["lines"] if line["test_name"] == "Urin-Status"]
    assert [(l["result_text"], l["unit"]) for l in urine] == [("negativ", None)]  # text kept, not a number
    assert len(table["lines"]) == 11  # the table ended at the blank line; text after it is not read
    assert any("6 values carried a marker" in issue for issue in table["issues"])


def test_a_full_history_fits_one_draft():
    # 56 tests x 9 dates, every cell filled with a marked value: the largest table of this kind.
    rows = [f"Synthetic test {i:02d} with a long name | 3.5 - 5.0 | mmol/l | " + " | ".join(f"{i % 9}.{d} (+)" for d in range(9)) + " |"
            for i in range(56)]
    text = "Complete Combined Table\n" + HEADER + "\n" + "\n".join(rows) + "\n"
    table = read_table([text], "Complete Combined Table")
    assert len(table["lines"]) == 504
    payload, _ = model.prepare(proposal("history.md", "Complete Combined Table", table), [text])
    assert len(json.dumps(payload)) < 262144  # intake.proposals.payload bound


def test_layout_variants():
    tabbed = "\n".join(line.replace(" | ", "\t").strip(" |") for line in (HEADER, HBA1C))
    split = ["Intro\nComplete Combined Table\n" + HEADER + "\n" + HBA1C + "\n", HEADER + "\n" + LDL + "\n\nEnd"]
    assert len(read_table(["Complete Combined Table\n" + tabbed], "Complete Combined Table")["lines"]) == 6
    across = read_table(split, "Complete Combined Table")  # continues on the next page after a repeated header
    assert len(across["lines"]) == 10 and {l["page"] for l in across["lines"]} == {1, 2}
    assert read_table(["no such heading here"], "Complete Combined Table")["found"] is False
    no_dates = read_table(["Complete Combined Table\nTest | Unit | Value |\nA | % | 1 |"], "Complete Combined Table")
    assert no_dates["lines"] == [] and "no column header is a date" in no_dates["issues"][0]


pytestmark_db = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]
USER = google_headers("user@example.com")


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    if not HAS_TEST_DB:
        pytest.skip("needs the throwaway database")
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("table") / "s")))
    try:
        assert cli(environment, "db", "migrate").returncode == 0
        superuser_query(environment, "SELECT health.create_subject('alex', 'Synthetic', 'UTC', 'test')")
        superuser_query(environment, "SELECT access.create_principal('google', 'user@example.com', 'user', 'alex', 'test')")
        yield environment
    finally:
        drop_test_database(environment)


@pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)")
def test_imported_transcription_to_clinical_stats(env, tmp_path):
    docs = tmp_path / "documents"
    seed = Seed(env, docs)
    file_id = seed.file("alex", "transcriptions/blood_test_history.md", DOCUMENT.encode())
    document_id = seed.document("alex", file_id, DOCUMENT)
    settings = Settings.from_env({**env, "HEALTH_DOCUMENTS_DIR": str(docs), "HEALTH_READ_RATE_LIMIT": "100000",
                                  "HEALTH_WRITE_RATE_LIMIT": "100000"})
    with TestClient(create_app(settings)) as web:
        sent = web.post(f"/api/intake/from-document/{document_id}", headers=USER, json={})
        assert sent.status_code == 201, sent.text
        upload = sent.json()
        assert upload["media_type"] == "text/markdown" and upload["filename"] == "blood_test_history.md"
        with jobs.Worker(settings, actor="worker:test") as worker:
            assert worker.run_next().state == "succeeded"
        doc, source = upload["document_id"], upload["sha256"]
        preview = web.get(f"/api/intake/documents/{doc}/table", headers=USER,
                          params={"heading": "Complete Combined Table"}).json()
        assert preview["lines"] == 11 and len(preview["rows"]) == 3
        assert superuser_query(env, "SELECT count(*) FROM intake.proposals")[0][0] == 0  # a preview writes nothing
        draft = web.post(f"/api/intake/documents/{doc}/table-draft", headers=USER, json={
            "expected_source": source, "expected_revision": None, "heading": "Complete Combined Table"})
        assert draft.status_code == 201, draft.text
        detail = web.get(f"/api/intake/documents/{doc}", headers=USER).json()
        payload = detail["proposal"]["payload"]
        assert payload["extraction_model"] == "table_parser" and len(payload["laboratories"]) == 11
        assert payload["clarifications"] and detail["proposal"]["hash_verified"] is True
        accepted = web.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json={
            "expected_source": source, "expected_revision": 1, "expected_proposal": detail["proposal"]["sha256"],
            "decision": "accept", "reason": "Checked against the table", "acknowledge_clarifications": True})
        assert accepted.status_code == 200, accepted.text

        names = {(g["context"]["alias"], g["context"]["unit"]): g for g in web.get("/api/clinical/mappings", headers=USER).json()["unmapped"]}
        assigned = web.post("/api/clinical/mappings", headers=USER, json={
            "contexts": [names[("Hba1C", "%")]["context"]], "canonical_metric": "lab.hba1c"})
        assert assigned.json()["lines_applied"] == 6
        web.post("/api/clinical/mappings", headers=USER, json={
            "contexts": [names[("LDL-Cholesterin", "mg/dl")]["context"]], "canonical_metric": "lab.cholesterol_ldl"})
        stats = {m["key"]: m for m in web.get("/api/clinical/stats", headers=USER).json()["metrics"]}
        hba1c = stats["lab.hba1c"]
        assert [p["date"] for p in hba1c["points"]] == ["2020-04-30", "2022-05-04", "2022-08-26", "2024-06-17",
                                                          "2026-01-30", "2026-10-01"]
        assert {p["category"] for p in hba1c["points"]} == {"prediabetes_range"} and hba1c["latest"]["value"] == "6.2"
        assert [p["value"] for p in stats["lab.cholesterol_ldl"]["points"]] == ["130", "128", "120", "99"]
        # Sending the same document again returns the same upload.
        again = web.post(f"/api/intake/from-document/{document_id}", headers=USER, json={})
        assert again.status_code in (200, 201), again.text
        assert again.json()["duplicate"] is True and again.json()["document_id"] == doc
