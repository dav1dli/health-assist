"""Revision changes (intake/revisions.diff): fields, paired lines, open questions. No database."""

from __future__ import annotations

from health_assist.intake import revisions


def lab(name, value, day="2026-01-02", **extra):
    return {"page": 1, "source_text": f"{name} {value}", "test_name": name, "result_text": value,
            "collection_date": day, **extra}


def test_first_revision_has_everything_added():
    changes = revisions.diff(None, {"title": "A", "laboratories": [lab("HbA1c", "6.2")], "clarifications": ["Q?"]})
    assert changes["counts"]["added"] == 1 and changes["questions"]["added"] == ["Q?"]
    assert changes["fields"] == [{"field": "title", "before": None, "after": "A"}]


def test_lines_are_paired_by_name_and_date():
    before = {"title": "A", "laboratories": [lab("HbA1c", "6.2"), lab("LDL", "130"), lab("HDL", "50")],
              "clarifications": ["Which date?", "Which unit?"]}
    after = {"title": "A", "laboratories": [lab("HbA1c", "6.4"), lab("HDL", "50"), lab("TG", "90")],
             "clarifications": ["Which unit?", "Fasting?"]}
    changes = revisions.diff(before, after)
    assert changes["counts"] == {"added": 1, "removed": 1, "changed": 1, "unchanged": 1}
    changed = next(line for line in changes["lines"] if line["change"] == "changed")
    assert changed["label"] == "HbA1c · 2026-01-02"
    assert {"field": "result_text", "before": "6.2", "after": "6.4"} in changed["fields"]
    assert {line["label"] for line in changes["lines"] if line["change"] != "changed"} == {"LDL · 2026-01-02", "TG · 2026-01-02"}
    assert changes["questions"] == {"resolved": ["Which date?"], "added": ["Fasting?"], "kept": ["Which unit?"]}
    assert changes["fields"] == []


def test_pharmacy_and_patient_name_changes():
    before = {"pharmacy": {"total_price": "12.50", "currency": None, "items": [{"product_name": "Examplol", "line_total": "12.50"}]}}
    after = {"patient_name": {"name": "Alex Example"},
             "pharmacy": {"total_price": "12.50", "currency": "EUR", "items": [{"product_name": "Examplol", "line_total": "12.50"}]}}
    changes = revisions.diff(before, after)
    assert {"field": "pharmacy.currency", "before": None, "after": "EUR"} in changes["fields"]
    assert {"field": "patient_name", "before": None, "after": "Alex Example"} in changes["fields"]
    assert changes["counts"]["unchanged"] == 1


def test_long_values_are_cut():
    changes = revisions.diff({"title": "a"}, {"title": "x" * 1000})
    assert len(changes["fields"][0]["after"]) == revisions.VALUE_MAX
