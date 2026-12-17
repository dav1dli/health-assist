"""Clinical stats and assay mapping against the throwaway database (synthetic data only).

An imported report (an observation under an old metric key) and accepted intake documents
(Markdown transcriptions, lab lines as text) are combined into one HbA1c series: the old key
is linked, the intake lab name is mapped once, a later document joins on acceptance. Units
are converted for display, values classified with the cited thresholds, duplicates merged.
"""

from __future__ import annotations

import shutil
from decimal import Decimal

import pytest
from conftest import (HAS_TEST_DB, cli, create_test_database, drop_test_database, google_headers, make_base_env,
                      make_secrets_dir, superuser_query)
from fastapi.testclient import TestClient
from test_clinical_db import Seed

from health_assist import jobs
from health_assist.clinical_reference import BY_KEY, classify, name_rule, normalize_name, normalize_unit, to_display
from health_assist.clinical_stats import parse_result
from health_assist.config import Settings
from health_assist.web import create_app

pytestmark = [
    pytest.mark.skipif(not HAS_TEST_DB, reason="needs the throwaway database (tests/backend/run_backend_tests.sh)"),
    pytest.mark.skipif(not shutil.which("tesseract"), reason="needs the OCR tools (tests/backend/run_backend_tests.sh)"),
]

USER = google_headers("user@example.com")
READER = google_headers("reader@example.com")


def test_reading_and_reference():
    assert parse_result("4,2") == ("=", Decimal("4.2")) and parse_result("< 0.5") == ("<", Decimal("0.5"))
    assert parse_result("≥ 90") == (">=", Decimal("90"))
    for text in ("ca. 4", "4-5", "positiv", "", None, "4.2 mmol/L"):
        assert parse_result(text) is None
    hba1c = BY_KEY["lab.hba1c"]
    assert to_display(hba1c, Decimal(48), "mmol/mol")[0].quantize(Decimal("0.01")) == Decimal("6.54")
    assert classify(hba1c, Decimal(48), "mmol/mol", None).category == "diabetes_range"   # ADA's own mmol/mol cut-point
    assert classify(hba1c, Decimal(47), "mmol/mol", None).category == "prediabetes_range"
    assert classify(hba1c, Decimal("5.6"), "%", None).category == "normal"
    assert normalize_unit("mL/min/1,73 m²") == "ml/min/1.73m2" and normalize_unit("mg/g Krea") == "mg/g"
    hdl = BY_KEY["lab.cholesterol_hdl"]
    assert classify(hdl, Decimal(45), "mg/dl", "female").category == "low"
    assert classify(hdl, Decimal(45), "mg/dl", None).category == "normal"
    assert to_display(BY_KEY["lab.cholesterol_ldl"], Decimal(3), "mmol/L")[0] == Decimal("116.01")
    assert classify(BY_KEY["lab.egfr"], Decimal(59), "mL/min/1.73m²", None).category == "g3a"
    assert to_display(hba1c, Decimal(5), "g/l") == (None, "g/l")


def test_lab_name_rules():
    assert normalize_name("LDL-Cholesterin i.S.") == ("ldl cholesterin", frozenset({"i s"}))
    assert normalize_name("Glukose, nüchtern (Plasma)")[0] == "glukose nuechtern"
    assert normalize_name("Albumin/Kreatinin-Quotient im Urin") == ("albumin kreatinin quotient", frozenset({"im urin"}))
    assert name_rule("HbA1c (IFCC)") == ("lab.hba1c", None) and name_rule("hs-CRP") == ("lab.crp_hs", None)
    assert name_rule("eGFR (CKD-EPI 2021)") == ("lab.egfr", None)
    assert name_rule("Triglyzeride") == ("lab.triglycerides", None)
    assert name_rule("LDL/HDL-Quotient") == (None, None)  # whole names only
    assert name_rule("Ferritin") == (None, None)
    metric, why = name_rule("Glukose")
    assert metric == "lab.glucose_fasting" and "fasting" in why
    assert name_rule("CRP")[0] == "lab.crp_hs" and name_rule("CRP")[1]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    environment = create_test_database(make_base_env(make_secrets_dir(tmp_path_factory.mktemp("stats") / "s")))
    try:
        assert cli(environment, "db", "migrate").returncode == 0
        superuser_query(environment, "SELECT health.create_subject('alex', 'Synthetic', 'UTC', 'test')")
        for email, role in (("user@example.com", "user"), ("reader@example.com", "reader")):
            superuser_query(environment, "SELECT access.create_principal('google', %s, %s, 'alex', 'test')", (email, role))
        yield environment
    finally:
        drop_test_database(environment)


@pytest.fixture(scope="module")
def settings(env):
    return Settings.from_env({**env, "HEALTH_READ_RATE_LIMIT": "100000", "HEALTH_WRITE_RATE_LIMIT": "100000"})


@pytest.fixture(scope="module")
def web(settings):
    with TestClient(create_app(settings)) as client:
        yield client


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def accepted_markdown(web, settings, filename: str, text: str, labs: list[dict], document_date: str | None) -> str:
    """Upload a Markdown transcription, let the worker read it, write and accept a draft."""
    created = ok(web.post("/api/intake/uploads", params={"filename": filename}, content=text.encode(),
                          headers={**USER, "Content-Type": "application/octet-stream"}), 201)
    with jobs.Worker(settings, actor="worker:test") as worker:
        assert worker.run_next().state == "succeeded"
    doc, source = created["document_id"], created["sha256"]
    proposal = {"document_type": "laboratory", "title": filename, "summary": "", "document_date": document_date,
                "laboratories": labs}
    revision = ok(web.post(f"/api/intake/documents/{doc}/proposals", headers=USER,
                           json={"expected_source": source, "expected_revision": None, "proposal": proposal}), 201)
    decided = ok(web.post(f"/api/intake/documents/{doc}/decisions", headers=USER, json={
        "expected_source": source, "expected_revision": 1, "expected_proposal": revision["sha256"],
        "decision": "accept", "reason": "synthetic"}))
    return decided


def lab(name, result, unit, source, day=None, reference="20-42"):
    return {"page": 1, "source_text": source, "test_name": name, "result_text": result, "unit": unit,
            "reference_text": reference, "collection_date": day}


def test_combined_series_mapping_and_links(env, settings, web, tmp_path):
    # An imported report under an old metric key (5.9 %, 2023-05-01), and its exact duplicate
    # (the same value and day) that also arrives as an intake transcription below.
    seed = Seed(env, tmp_path)
    file_id = seed.file("alex", "originals/report-2023.pdf", b"%PDF-1.4 synthetic report")
    seed.observation("alex", [seed.record("alex", file_id, "lab:1", day="2023-05-01")], metric="lab.legacy_hba1c",
                     value="5.9", unit="%", day="2023-05-01", reference="4.8-5.9 %")
    seed.observation("alex", [seed.record("alex", file_id, "lab:2", day="2023-05-01")], metric="lab.legacy_hba1c",
                     value="6.1", unit="%", day="2023-06-01", unit_status="unverified")

    page = "# Synthetic lab\n| Synth-A1c (IFCC) | 41 | mmol/mol |\n| Synth-A1c (IFCC) | < 20 | mmol/mol |\n| Synth-A1c | 5,9 | % |\n"
    accepted_markdown(web, settings, "lab-2024.md", page, [
        lab("Synth-A1c (IFCC)", "41", "mmol/mol", "| Synth-A1c (IFCC) | 41 | mmol/mol |", "2024-03-04"),
        lab("Synth-A1c (IFCC)", "< 20", "mmol/mol", "| Synth-A1c (IFCC) | < 20 | mmol/mol |", "2024-03-05"),
        lab("Synth-A1c", "5,9", "%", "| Synth-A1c | 5,9 | % |", "2023-05-01", reference="4.8-5.9")], "2024-03-04")

    # Nothing joins yet (names no automatic rule knows): unmapped names and the unlinked imported key are listed.
    before = ok(web.get("/api/clinical/stats", headers=READER))
    assert next(m for m in before["metrics"] if m["key"] == "lab.hba1c")["points"] == []
    overview = ok(web.get("/api/clinical/mappings", headers=READER))
    names = {(g["context"]["alias"], g["context"]["unit"]): g for g in overview["unmapped"]}
    assert names[("Synth-A1c (IFCC)", "mmol/mol")]["count"] == 2 and names[("Synth-A1c", "%")]["count"] == 1
    assert {g["status"] for g in overview["unmapped"]} == {"other"} and overview["needs_decision"] == 0
    assert [m["metric"] for m in overview["observation_metrics"]] == ["lab.legacy_hba1c"]
    assert "lab.hba1c" in [p["key"] for p in overview["panel"]]

    # A reader cannot map; the user maps both names and links the old key.
    contexts = [names[("Synth-A1c (IFCC)", "mmol/mol")]["context"], names[("Synth-A1c", "%")]["context"]]
    assert web.post("/api/clinical/mappings", headers=READER, json={"contexts": contexts,
                                                                    "canonical_metric": "lab.hba1c"}).status_code == 403
    mapped = ok(web.post("/api/clinical/mappings", headers=USER, json={"contexts": contexts,
                                                                       "canonical_metric": "lab.hba1c"}), 201)
    assert mapped == {"canonical_metric": "lab.hba1c", "mappings_created": 2, "lines_applied": 3}
    ok(web.post("/api/clinical/metric-links", headers=USER, json={
        "observation_metric": "lab.legacy_hba1c", "canonical_metric": "lab.hba1c",
        "reason": "The old reports' HbA1c in percent"}), 201)

    hba1c = next(m for m in ok(web.get("/api/clinical/stats", headers=READER))["metrics"] if m["key"] == "lab.hba1c")
    by_date = {p["date"]: p for p in hba1c["points"]}
    assert set(by_date) == {"2023-05-01", "2024-03-04", "2024-03-05"}
    duplicate = by_date["2023-05-01"]  # imported report and intake transcription: one point, two sources
    assert sorted(s["kind"] for s in duplicate["sources"]) == ["intake_document", "reviewed_document"]
    assert duplicate["category"] == "prediabetes_range" and duplicate["converted"] is False
    ifcc = by_date["2024-03-04"]
    assert ifcc["converted"] is True and ifcc["original"] == {"value": "41", "unit": "mmol/mol"}
    assert ifcc["value"] == "5.9" and ifcc["category"] == "prediabetes_range"
    limit = by_date["2024-03-05"]
    assert limit["qualifier"] == "<" and limit["category"] is None
    assert hba1c["latest"]["date"] == "2024-03-04"
    assert {"reason": "unverified unit or quality", "count": 1} in hba1c["excluded"]
    assert hba1c["source"]["name"].startswith("ADA Standards of Care in Diabetes—2026")
    assert "not a diagnosis" in hba1c["disclaimer"]

    # A later document with the same lab name joins on acceptance; text that is not a number is counted.
    page2 = "# Later\n| Synth-A1c (IFCC) | 49 | mmol/mol |\n| Synth-A1c (IFCC) | folgt | mmol/mol |\n"
    decided = accepted_markdown(web, settings, "lab-2025.md", page2, [
        lab("Synth-A1c (IFCC)", "49", "mmol/mol", "| Synth-A1c (IFCC) | 49 | mmol/mol |", "2025-02-01"),
        lab("Synth-A1c (IFCC)", "folgt", "mmol/mol", "| Synth-A1c (IFCC) | folgt | mmol/mol |", "2025-02-02")], None)
    assert decided["lines_mapped"] == 2
    hba1c = next(m for m in ok(web.get("/api/clinical/stats", headers=READER))["metrics"] if m["key"] == "lab.hba1c")
    assert hba1c["latest"]["date"] == "2025-02-01" and hba1c["latest"]["category"] == "diabetes_range"
    assert {"reason": "result text is not a plain number", "count": 1} in hba1c["excluded"]
    assert ok(web.get("/api/clinical/mappings", headers=READER))["unmapped"] == []

    # Revoking a mapping takes its lines out again; nothing is deleted.
    mapping = next(m for m in ok(web.get("/api/clinical/mappings", headers=READER))["mappings"]
                   if m["context"]["unit"] == "mmol/mol")
    assert mapping["applied_count"] == 4
    ok(web.post(f"/api/clinical/mappings/{mapping['mapping_id']}/versions/{mapping['version']}/revoke", headers=USER,
                json={"reason": "synthetic revocation"}))
    hba1c = next(m for m in ok(web.get("/api/clinical/stats", headers=READER))["metrics"] if m["key"] == "lab.hba1c")
    assert {p["date"] for p in hba1c["points"]} == {"2023-05-01"}
    assert superuser_query(env, "SELECT count(*) FROM assay.result_applications")[0][0] == 5


def test_sex_waist_and_metabolic_syndrome(env, settings, web, tmp_path):
    seed = Seed(env, tmp_path)
    file_id = seed.file("alex", "originals/lipids.pdf", b"%PDF-1.4 synthetic lipids")
    for index, (metric, value, day) in enumerate((("lab.cholesterol_hdl", "45", "2024-06-01"),
                                                  ("lab.triglycerides", "160", "2024-06-01"),
                                                  ("lab.glucose_fasting", "98", "2024-06-01"))):
        seed.observation("alex", [seed.record("alex", file_id, f"lipid:{index}", day=day)], metric=metric, value=value,
                         unit="mg/dL", day=day)
    ok(web.post("/api/wellbeing/body/measurements", headers=USER,
                json={"measurement": "body_composition.waist_circumference", "day": "2024-06-02", "value": "85"}))

    def checklist():
        data = ok(web.get("/api/clinical/stats", headers=READER))
        hdl = next(m for m in data["metrics"] if m["key"] == "lab.cholesterol_hdl")
        return data["sex"], hdl["latest"]["category"], {c["key"]: c["met"] for c in data["metabolic_syndrome"]["criteria"]}, \
            data["metabolic_syndrome"]

    sex, hdl, met, _ = checklist()  # sex unknown: HDL 45 and waist 85 lie between the cut-points
    assert sex is None and hdl == "normal"
    assert met == {"waist": None, "triglycerides": True, "hdl": None, "blood_pressure": None, "glucose": False}
    assert web.put("/api/profile/sex", headers=READER, json={"sex": "female"}).status_code == 403
    ok(web.put("/api/profile/sex", headers=USER, json={"sex": "female"}))
    assert ok(web.get("/api/profile", headers=USER))["sex"]["value"] == "female"
    sex, hdl, met, mets = checklist()
    assert sex == "female" and hdl == "low"
    assert met == {"waist": True, "triglycerides": True, "hdl": True, "blood_pressure": None, "glucose": False}
    assert (mets["met"], mets["known"], mets["threshold"]) == (3, 4, 3)
    assert "Not a diagnosis" in mets["note"] and mets["source"]["detail"].startswith("Circulation 2009")
    ok(web.put("/api/profile/sex", headers=USER, json={"sex": None}))
    assert checklist()[0] is None
    assert web.put("/api/profile/sex", headers=USER, json={"sex": "other"}).status_code == 422


def test_automatic_assignment(env, settings, web, tmp_path):
    """Known names with a fitting unit join on acceptance; ambiguous names, unit mismatches and
    urine values wait for a person; a person's assignment is reused for later reports of the
    same name and unit; a revoked automatic assignment is not made again."""
    page = ("# Auto lab\n| HbA1c | 5,8 | % |\n| LDL-Cholesterin | 131 | mg/dl |\n| Glukose | 97 | mg/dl |\n"
            "| Triglyceride | 1,2 | g/l |\n| Ferritin | 80 | ng/ml |\n| CRP | 2 | mg/l |\n"
            "| Glukose nüchtern i.U. | 5 | mg/dl |\n| Albumin/Kreatinin-Quotient | 12 | mg/g Krea |\n")
    lines = [lab("HbA1c", "5,8", "%", "| HbA1c | 5,8 | % |", "2026-11-02", reference="< 5,7"),
             lab("LDL-Cholesterin", "131", "mg/dl", "| LDL-Cholesterin | 131 | mg/dl |", "2026-11-02", reference="< 116"),
             lab("Glukose", "97", "mg/dl", "| Glukose | 97 | mg/dl |", "2026-11-02", reference="70-99"),
             lab("Triglyceride", "1,2", "g/l", "| Triglyceride | 1,2 | g/l |", "2026-11-02", reference="< 1,5"),
             lab("Ferritin", "80", "ng/ml", "| Ferritin | 80 | ng/ml |", "2026-11-02", reference="30-400"),
             lab("CRP", "2", "mg/l", "| CRP | 2 | mg/l |", "2026-11-02", reference="< 5"),
             lab("Glukose nüchtern i.U.", "5", "mg/dl", "| Glukose nüchtern i.U. | 5 | mg/dl |", "2026-11-02",
                 reference="< 15"),
             lab("Albumin/Kreatinin-Quotient", "12", "mg/g Krea", "| Albumin/Kreatinin-Quotient | 12 | mg/g Krea |",
                 "2026-11-02", reference="< 30")]
    decided = accepted_markdown(web, settings, "auto-lab.md", page, lines, "2026-11-02")
    assert (decided["lines_mapped"], decided["auto_assigned"], decided["needs_decision"], decided["unmapped"]) == (3, 3, 4, 5)

    stats = {m["key"]: m for m in ok(web.get("/api/clinical/stats", headers=READER))["metrics"]}
    assert "2026-11-02" in [p["date"] for p in stats["lab.cholesterol_ldl"]["points"]]
    assert "2026-11-02" in [p["date"] for p in stats["lab.uacr"]["points"]]
    overview = ok(web.get("/api/clinical/mappings", headers=READER))
    groups = {g["context"]["alias"]: g for g in overview["unmapped"] if not g["context"]["alias"].startswith("Synth")}
    assert {name: g["status"] for name, g in groups.items()} == {
        "Glukose": "needs_decision", "Triglyceride": "needs_decision", "CRP": "needs_decision",
        "Glukose nüchtern i.U.": "needs_decision", "Ferritin": "other"}
    assert "fasting" in groups["Glukose"]["hint"] and "g/l" in groups["Triglyceride"]["hint"]
    assert "urine" in groups["Glukose nüchtern i.U."]["hint"] and overview["needs_decision"] == 4
    auto = [m for m in overview["mappings"] if m["created_in"] == "auto"]
    assert {(m["context"]["alias"], m["basis"]) for m in auto} >= {("HbA1c", "lab_name_list"),
                                                                    ("LDL-Cholesterin", "lab_name_list")}
    assert all(m["reviewer"] == "google:user@example.com" for m in auto)

    # A second report from another laboratory, accepted before anyone decided about "Glukose".
    page2 = "# Other lab\n| Glukose | 101 | mg/dl |\n| LDL-Cholesterin | 3,1 | mmol/l |\n| HbA1c | 6,0 | % |\n"
    decided = accepted_markdown(web, settings, "auto-lab-2.md", page2, [
        lab("Glukose", "101", "mg/dl", "| Glukose | 101 | mg/dl |", "2026-12-01", reference="60-100"),
        lab("LDL-Cholesterin", "3,1", "mmol/l", "| LDL-Cholesterin | 3,1 | mmol/l |", "2026-12-01", reference="< 3,0"),
        lab("HbA1c", "6,0", "%", "| HbA1c | 6,0 | % |", "2026-12-01", reference="4,0-5,6")], "2026-12-01")
    assert (decided["auto_assigned"], decided["needs_decision"]) == (2, 1)
    only = ok(web.get("/api/clinical/mappings", headers=READER, params={"document_id": decided["document_id"]}))
    assert [g["context"]["reference_text"] for g in only["unmapped"]] == ["60-100"]

    # The person decides the first "Glukose" once; the rules carry it to the other report.
    assert web.post("/api/clinical/mappings/auto", headers=READER, json={}).status_code == 403
    ok(web.post("/api/clinical/mappings", headers=USER, json={
        "contexts": [groups["Glukose"]["context"]], "canonical_metric": "lab.glucose_fasting",
        "reason": "Taken fasting, as the report header says"}), 201)
    assert ok(web.post("/api/clinical/mappings/auto", headers=USER, json={}))["auto_assigned"] == 1
    glucose = next(m for m in ok(web.get("/api/clinical/stats", headers=READER))["metrics"]
                   if m["key"] == "lab.glucose_fasting")
    assert {"2026-11-02", "2026-12-01"} <= {p["date"] for p in glucose["points"]}
    assert "Glukose" not in {g["context"]["alias"] for g in ok(web.get("/api/clinical/mappings", headers=READER))["unmapped"]}

    # Revoking the automatic HbA1c assignments: a later HbA1c line is not assigned again.
    for mapping in [m for m in ok(web.get("/api/clinical/mappings", headers=READER))["mappings"]
                    if m["context"]["alias"] == "HbA1c" and m["created_in"] == "auto"]:
        ok(web.post(f"/api/clinical/mappings/{mapping['mapping_id']}/versions/{mapping['version']}/revoke",
                    headers=USER, json={"reason": "synthetic: not this assay"}))
    decided = accepted_markdown(web, settings, "auto-lab-3.md", "# Third\n| HbA1c | 6,1 | % |\n", [
        lab("HbA1c", "6,1", "%", "| HbA1c | 6,1 | % |", "2026-12-10", reference="< 6,0")], "2026-12-10")
    assert (decided["lines_mapped"], decided["needs_decision"], decided["unmapped"]) == (0, 0, 1)
    hba1c = [g for g in ok(web.get("/api/clinical/mappings", headers=READER))["unmapped"] if g["context"]["alias"] == "HbA1c"]
    assert {g["status"] for g in hba1c} == {"revoked"}
