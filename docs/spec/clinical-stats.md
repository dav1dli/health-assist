# Spec: Clinical Stats (metabolic panel) and Assay Mapping

Status: implemented (December 2026). Replaces the "Clinical stats" placeholder and the backlog items "Assay
mapping write path" and (in part) "Intake lab results as observations".

## 1. Goal

One page, Clinical › Clinical stats, with the metabolic-health lab metrics of a subject:
latest value with its classification, a trend chart with the classification thresholds as
bands, every value from every report combined, each traceable to its document. Thresholds come
from current authoritative sources, cited on the page. Nothing on the page is a diagnosis.

Most lab results of the household arrive as Markdown transcriptions through intake, where an
accepted lab line is stored as text. They join a metric through a reviewed **assay mapping**;
imported (bundle) observations join by their metric key.

## 2. Decisions (agreed)

| Topic | Decision |
|---|---|
| Combining | A mapping step in the web app: a person maps each test name (with its unit and context) once to a metric; every matching accepted line, now and later, joins the metric. Hermes may suggest mappings later; a person approves |
| Display units | Conventional: HbA1c `%`, glucose and lipids `mg/dL`. Other units are converted for display only, with the factor shown and the point marked "converted"; stored values never change |
| Extras this round | Biological sex in the profile (sex-specific thresholds), waist circumference as a body measurement, a metabolic syndrome criteria checklist |

## 3. Assay mapping write path

The existing tables (`assay.*`, [../reference/clinical.md](../reference/clinical.md) §5) are
used as designed; only writers are added (new migration, `health_web_write` functions).

| Step | Effect |
|---|---|
| Unmapped names | `GET /api/clinical/mappings/candidates`: accepted intake lab lines without an active application, grouped by context (`test_name`, `unit`, `specimen`, `method`, `laboratory`, `reference_text`) with count, date range and one example line (value and document) |
| Map | `POST /api/clinical/mappings`: context + canonical metric (one of the known metrics, §4, or another `lab.*` key) + reason. Creates a mapping version (payload `canonical_metric`, `context`, the evidence line and its fingerprint), approves it in the same transaction (the person who maps is the reviewer; the proposer is recorded as the same actor), and applies it to every accepted line with exactly that context |
| Later documents | Accepting an intake proposal applies every active mapping whose context matches a new line (inside `intake.decide`) |
| Imported metrics | The same step lists the metric keys of imported observations that are not yet linked (key, units, count, date range). Linking one to a panel metric (`assay.metric_links`: observation key → canonical metric, actor, reason; revocable) lets its observations join that metric. Keys already equal to a panel key need no link |
| Revoke | `POST /api/clinical/mappings/{id}/revoke` (or `…/metric-links/{id}/revoke`) with a reason: the mapping and its applications stop counting; nothing is deleted |
| Roles | List: `reader`; map and revoke: `user` (own subject) and `admin` |

Context matching stays exact (`null` is not a wildcard); a lab that changes its unit or name
needs its own mapping, so values measured differently never merge silently.

## 4. Metrics, values and units

| Metric (key) | Display unit | Accepted units (conversion) |
|---|---|---|
| HbA1c (`lab.hba1c`) | % | % ; mmol/mol (IFCC → NGSP: % = mmol/mol × 0.09148 + 2.152) |
| Fasting glucose (`lab.glucose_fasting`) | mg/dL | mg/dL ; mmol/L (× 18.016) |
| Total cholesterol (`lab.cholesterol_total`) | mg/dL | mg/dL ; mmol/L (× 38.67) |
| LDL cholesterol (`lab.cholesterol_ldl`) | mg/dL | as total |
| HDL cholesterol (`lab.cholesterol_hdl`) | mg/dL | as total |
| Non-HDL cholesterol (`lab.cholesterol_non_hdl`) | mg/dL | as total |
| Triglycerides (`lab.triglycerides`) | mg/dL | mg/dL ; mmol/L (× 88.57) |
| eGFR (`lab.egfr`) | mL/min/1.73 m² | as is |
| Urine albumin/creatinine (`lab.uacr`) | mg/g | mg/g ; mg/mmol (× 8.84) |
| hs-CRP (`lab.crp_hs`) | mg/L | mg/L ; mg/dL (× 10) |

Imported observations join by metric key: the panel key itself or a key linked to it (§3). A value counts only if it is a number with qualifier `=` (`<`/`>` values are
listed, drawn as open markers at the bound, never averaged), its unit is one of the accepted
units (unknown units are listed, not drawn), and it is not a duplicate: the same metric, day
and value from two sources (e.g. an imported report and its intake transcription) is shown
once with both sources. Intake text is read strictly (`4,2` and `4.2` are numbers; `ca. 4`,
`4-5`, `positiv` are not). Date: the line's `collection_date`, else the accepted proposal's
`document_date`; lines with neither are listed as "undated", not drawn.

## 5. Thresholds

One reference table in the backend (`clinical_reference.py`, like the blood-pressure table)
drives the bands, the category of each value and the citation on the page. Each entry names
its source, year and section. Sources to be verified against the current versions at
implementation: ADA Standards of Care in Diabetes 2026 (HbA1c, fasting glucose); NCEP ATP III
classification (total, LDL, non-HDL cholesterol, triglycerides, HDL) and ESC/EAS dyslipidaemia
guidelines with the 2025 focused update (LDL goals by cardiovascular risk, shown as optional
goal lines, not bands); KDIGO 2024 (eGFR G1–G5, albuminuria A1–A3); AHA/CDC (hs-CRP risk
categories); the harmonized metabolic syndrome definition (Alberti et al., 2009) for the
checklist. Sex-specific thresholds (HDL, waist) use the profile's sex; without it, both are
shown.

Every chart and card says "classification thresholds from <source>; not a diagnosis". A single
value is never presented as a condition (e.g. ADA requires a confirming test).

## 6. The page

- Cards per metric: latest value in the display unit, its category, date, source document; a
  "converted from …" note when converted.
- Trend chart per metric (the existing chart components): points per value, coloured by
  category, threshold bands behind, source on hover, click → document; limit values as open
  markers. Windows: all time and the last 5 years.
- Metabolic syndrome criteria: each of the five (waist, triglycerides, HDL, blood pressure from
  wellbeing, fasting glucose) with the latest value, its date and whether it meets the criterion;
  "n of 5 criteria met" labelled as a count of criteria, not a diagnosis.
- Mapping: a "Unmapped lab names" section linking to the mapping step (§3).

## 7. Profile and body

- Profile: biological sex (`female`, `male`, unknown), a profile entry like birth date and
  height.
- Body › composition: waist circumference (cm) as a manual body measurement.

## 8. Delivery

1. Mapping write path, value reading and the combined series (backend, schema, tests).
2. Reference table with verified thresholds; the Clinical stats page; the mapping step UI.
3. Sex, waist, metabolic syndrome checklist; docs.
