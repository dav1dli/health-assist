"""Clinical stats reference: the metabolic panel metrics, display units and conversions, and
the classification thresholds with their sources (docs/spec/clinical-stats.md §4-5).

ONE table per metric drives the chart bands, the category of each value and the citation
shown on the page, like the blood-pressure table in wellbeing/reference.py. Thresholds are
classification cut-points of the cited source, never a diagnosis: a single value does not
establish a condition (e.g. ADA requires a confirming test). Values are classified in their
own unit when the source states that unit's cut-points (HbA1c mmol/mol, glucose mmol/L,
albuminuria mg/mmol); otherwise after conversion to the display unit.

Sources (checked December 2026):
- ADA, Standards of Care in Diabetes—2026, §2 Diagnosis and Classification of Diabetes,
  Diabetes Care 2026;49(Suppl 1):S27-S49, doi:10.2337/dc26-S002 (Tables 2.1, 2.2).
- NCEP ATP III, Third Report of the Expert Panel on Detection, Evaluation, and Treatment of
  High Blood Cholesterol in Adults, Executive Summary, JAMA 2001;285:2486 (Table 2); non-HDL
  cholesterol: ATP III's secondary target, 30 mg/dL above the LDL cut-points.
- 2019 ESC/EAS Guidelines for the management of dyslipidaemias, Eur Heart J 2020;41:111, LDL-C
  goals by cardiovascular risk, unchanged in the 2025 Focused Update (Mach et al., Eur Heart J
  2025, doi:10.1093/eurheartj/ehaf190).
- KDIGO 2024 Clinical Practice Guideline for the Evaluation and Management of CKD, Kidney Int
  2024;105(4S):S117-S314 (GFR categories G1-G5, albuminuria categories A1-A3).
- Pearson et al., Markers of inflammation and cardiovascular disease (CDC/AHA), Circulation
  2003;107:499-511 (hs-CRP <1, 1 to <3, >=3 mg/L).
- Alberti et al., Harmonizing the metabolic syndrome, Circulation 2009;120:1640-1645 (any 3 of 5;
  waist cut-points national/regional: IDF Europid >=94 cm men, >=80 cm women).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

D = Decimal


@dataclass(frozen=True)
class Band:
    """Values >= ``lower`` (and < the next band's lower) get ``category``."""
    lower: Decimal | None
    category: str
    label: str
    tone: str  # good | warn | bad | info


@dataclass(frozen=True)
class Source:
    name: str
    detail: str
    url: str


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    display_unit: str
    # normalized unit -> factor to the display unit (value_display = value * factor, or a callable)
    units: dict
    bands: tuple[Band, ...]
    source: Source
    note: str = ""
    # unit -> bands in that unit, when the source states them (classification uses these)
    native_bands: dict = field(default_factory=dict)
    sex_bands: dict = field(default_factory=dict)  # sex -> bands (display unit), e.g. HDL
    goals: tuple = ()  # optional goal lines: (value, label)
    decimals: int = 0


ADA = Source("ADA Standards of Care in Diabetes—2026, §2",
             "Diabetes Care 2026;49(Suppl 1):S27–S49, Tables 2.1–2.2",
             "https://diabetesjournals.org/care/article/49/Supplement_1/S27/163926/2-Diagnosis-and-Classification-of-Diabetes")
ATP3 = Source("NCEP ATP III", "Executive Summary, JAMA 2001;285:2486, Table 2",
              "https://www.nhlbi.nih.gov/files/docs/guidelines/atp3xsum.pdf")
ESC = Source("ESC/EAS dyslipidaemia guidelines 2019, unchanged goals in the 2025 Focused Update",
             "Eur Heart J 2025, doi:10.1093/eurheartj/ehaf190",
             "https://www.escardio.org/guidelines/clinical-practice-guidelines/all-esc-practice-guidelines/dyslipidaemias/")
KDIGO = Source("KDIGO 2024 CKD guideline", "Kidney Int 2024;105(4S):S117–S314, GFR and albuminuria categories",
               "https://kdigo.org/guidelines/ckd-evaluation-and-management/kdigo-2024-ckd-guideline/")
CDC_AHA = Source("CDC/AHA statement on markers of inflammation", "Circulation 2003;107:499–511",
                 "https://www.ahajournals.org/doi/10.1161/01.cir.0000052939.59093.45")
METS = Source("Harmonizing the metabolic syndrome (IDF, NHLBI, AHA, WHF, IAS, IASO)", "Circulation 2009;120:1640–1645",
              "https://www.ahajournals.org/doi/10.1161/circulationaha.109.192644")

CHOL_FACTOR = D("38.67")    # mmol/L -> mg/dL (cholesterol)
TG_FACTOR = D("88.57")      # mmol/L -> mg/dL (triglycerides)
GLUCOSE_FACTOR = D("18.016")


def _hba1c_from_ifcc(value: Decimal) -> Decimal:
    """IFCC mmol/mol -> NGSP % (master equation: NGSP = 0.09148 x IFCC + 2.152)."""
    return value * D("0.09148") + D("2.152")


MG_DL = {"mg/dl": D(1)}
_LIPID_BANDS_LDL = (Band(None, "optimal", "optimal", "good"), Band(D(100), "near_optimal", "near optimal", "good"),
                    Band(D(130), "borderline_high", "borderline high", "warn"), Band(D(160), "high", "high", "bad"),
                    Band(D(190), "very_high", "very high", "bad"))

PANEL: tuple[Metric, ...] = (
    Metric("lab.hba1c", "HbA1c", "%", {"%": D(1), "mmol/mol": _hba1c_from_ifcc},
           (Band(None, "normal", "normal", "good"), Band(D("5.7"), "prediabetes_range", "prediabetes range", "warn"),
            Band(D("6.5"), "diabetes_range", "diabetes range", "bad")), ADA,
           "Diabetes needs a confirming test (ADA). HbA1c can be misleading with anaemia, haemoglobin variants or recent "
           "blood loss.",
           native_bands={"mmol/mol": (Band(None, "normal", "normal", "good"),
                                      Band(D(39), "prediabetes_range", "prediabetes range", "warn"),
                                      Band(D(48), "diabetes_range", "diabetes range", "bad"))}, decimals=1),
    Metric("lab.glucose_fasting", "Fasting glucose", "mg/dL", {"mg/dl": D(1), "mmol/l": GLUCOSE_FACTOR},
           (Band(None, "normal", "normal", "good"), Band(D(100), "impaired_fasting", "impaired fasting glucose", "warn"),
            Band(D(126), "diabetes_range", "diabetes range", "bad")), ADA,
           "Fasting means no caloric intake for at least 8 hours. Diabetes needs a confirming test (ADA).",
           native_bands={"mmol/l": (Band(None, "normal", "normal", "good"),
                                    Band(D("5.6"), "impaired_fasting", "impaired fasting glucose", "warn"),
                                    Band(D("7.0"), "diabetes_range", "diabetes range", "bad"))}),
    Metric("lab.cholesterol_ldl", "LDL cholesterol", "mg/dL", {"mg/dl": D(1), "mmol/l": CHOL_FACTOR},
           _LIPID_BANDS_LDL, ATP3,
           "Personal LDL goals depend on cardiovascular risk (ESC/EAS): shown as goal lines, not as a classification.",
           goals=((D(116), "goal, low risk (ESC/EAS)"), (D(100), "goal, moderate risk"), (D(70), "goal, high risk"),
                  (D(55), "goal, very high risk"))),
    Metric("lab.cholesterol_total", "Total cholesterol", "mg/dL", {"mg/dl": D(1), "mmol/l": CHOL_FACTOR},
           (Band(None, "desirable", "desirable", "good"), Band(D(200), "borderline_high", "borderline high", "warn"),
            Band(D(240), "high", "high", "bad")), ATP3),
    Metric("lab.cholesterol_hdl", "HDL cholesterol", "mg/dL", {"mg/dl": D(1), "mmol/l": CHOL_FACTOR},
           (Band(None, "low", "low", "bad"), Band(D(40), "normal", "normal", "good"), Band(D(60), "high", "high", "good")),
           ATP3, "Low HDL is <40 mg/dL for men; the metabolic syndrome criteria use <50 mg/dL for women.",
           sex_bands={"female": (Band(None, "low", "low (women)", "bad"), Band(D(50), "normal", "normal", "good"),
                                 Band(D(60), "high", "high", "good"))}),
    Metric("lab.cholesterol_non_hdl", "Non-HDL cholesterol", "mg/dL", {"mg/dl": D(1), "mmol/l": CHOL_FACTOR},
           (Band(None, "optimal", "optimal", "good"), Band(D(130), "near_optimal", "near optimal", "good"),
            Band(D(160), "borderline_high", "borderline high", "warn"), Band(D(190), "high", "high", "bad"),
            Band(D(220), "very_high", "very high", "bad")), ATP3,
           "ATP III's secondary target: the LDL cut-points plus 30 mg/dL."),
    Metric("lab.triglycerides", "Triglycerides", "mg/dL", {"mg/dl": D(1), "mmol/l": TG_FACTOR},
           (Band(None, "normal", "normal", "good"), Band(D(150), "borderline_high", "borderline high", "warn"),
            Band(D(200), "high", "high", "bad"), Band(D(500), "very_high", "very high", "bad")), ATP3,
           "Classification for fasting samples."),
    Metric("lab.egfr", "eGFR", "mL/min/1.73 m²", {"ml/min/1.73m2": D(1)},
           (Band(None, "g5", "G5 kidney failure", "bad"), Band(D(15), "g4", "G4 severely decreased", "bad"),
            Band(D(30), "g3b", "G3b moderately to severely decreased", "bad"),
            Band(D(45), "g3a", "G3a mildly to moderately decreased", "warn"),
            Band(D(60), "g2", "G2 mildly decreased", "info"), Band(D(90), "g1", "G1 normal or high", "good")), KDIGO,
           "CKD needs abnormalities for at least 3 months; G1 and G2 are not CKD without other markers of kidney damage.",
           decimals=0),
    Metric("lab.uacr", "Urine albumin/creatinine", "mg/g", {"mg/g": D(1), "mg/mmol": D("8.84")},
           (Band(None, "a1", "A1 normal to mildly increased", "good"), Band(D(30), "a2", "A2 moderately increased", "warn"),
            Band(D(300), "a3", "A3 severely increased", "bad")), KDIGO,
           "Persistent for at least 3 months (KDIGO).",
           native_bands={"mg/mmol": (Band(None, "a1", "A1 normal to mildly increased", "good"),
                                     Band(D(3), "a2", "A2 moderately increased", "warn"),
                                     Band(D(30), "a3", "A3 severely increased", "bad"))}, decimals=1),
    Metric("lab.crp_hs", "hs-CRP", "mg/L", {"mg/l": D(1), "mg/dl": D(10)},
           (Band(None, "low", "low cardiovascular risk", "good"), Band(D(1), "moderate", "moderate", "warn"),
            Band(D(3), "high", "high", "bad")), CDC_AHA,
           "For cardiovascular risk, two measurements two weeks apart are averaged; above 10 mg/L look for infection or "
           "inflammation first.", decimals=1),
)

BY_KEY = {metric.key: metric for metric in PANEL}
PANEL_KEYS = tuple(BY_KEY)

# Metabolic syndrome (harmonized 2009): any 3 of 5. Waist: IDF Europid cut-points.
METS_CRITERIA = (
    ("waist", "Waist circumference", "≥ 94 cm (men) / ≥ 80 cm (women), IDF Europid cut-points"),
    ("triglycerides", "Triglycerides", "≥ 150 mg/dL, or drug treatment"),
    ("hdl", "HDL cholesterol", "< 40 mg/dL (men) / < 50 mg/dL (women), or drug treatment"),
    ("blood_pressure", "Blood pressure", "≥ 130 systolic and/or ≥ 85 diastolic mmHg, or drug treatment"),
    ("glucose", "Fasting glucose", "≥ 100 mg/dL, or drug treatment"),
)
METS_WAIST = {"male": D(94), "female": D(80)}


def normalize_unit(unit: str | None) -> str | None:
    """A comparable form of a printed unit: lower case, no spaces, decimal comma as point,
    superscripts as digits; ``mg/g Krea`` and similar suffixes are dropped."""
    if not unit:
        return None
    text = unit.strip().lower().replace(" ", "").replace(",", ".").replace("²", "2").replace("µ", "u")
    text = re.sub(r"(krea|creat|kreatinin|creatinine)$", "", text)
    aliases = {"mg/100ml": "mg/dl", "mmol/lit": "mmol/l", "ml/min/1.73qm": "ml/min/1.73m2",
               "ml/min/1.73m^2": "ml/min/1.73m2", "ml/min": None, "%hb": "%", "%ofhb": "%", "mmol/molhb": "mmol/mol"}
    return aliases.get(text, text)


def to_display(metric: Metric, value: Decimal, unit: str | None) -> tuple[Decimal | None, str | None]:
    """(value in the display unit, the normalized source unit) or (None, unit) if the unit is unknown."""
    normalized = normalize_unit(unit)
    factor = metric.units.get(normalized) if normalized else None
    if factor is None:
        return None, normalized
    converted = factor(value) if callable(factor) else value * factor
    return converted, normalized


def classify(metric: Metric, value: Decimal, unit: str | None, sex: str | None) -> Band | None:
    """The band of a value: in its own unit when the source states that unit's cut-points,
    else in the display unit (sex-specific bands when the sex is known)."""
    normalized = normalize_unit(unit)
    if normalized in metric.native_bands:
        bands, comparable = metric.native_bands[normalized], value
    else:
        comparable, _ = to_display(metric, value, unit)
        if comparable is None:
            return None
        bands = metric.sex_bands.get(sex or "", metric.bands)
    found = None
    for band in bands:
        if band.lower is None or comparable >= band.lower:
            found = band
    return found


def reference(metric: Metric) -> dict:
    """The table a chart and card show: bands (display unit), goals, source, note."""
    def bands(items):
        return [{"lower": str(b.lower) if b.lower is not None else None, "category": b.category, "label": b.label,
                 "tone": b.tone} for b in items]
    return {"key": metric.key, "label": metric.label, "display_unit": metric.display_unit,
            "decimals": metric.decimals, "bands": bands(metric.bands),
            "sex_bands": {sex: bands(items) for sex, items in metric.sex_bands.items()},
            "goals": [{"value": str(value), "label": label} for value, label in metric.goals],
            "source": {"name": metric.source.name, "detail": metric.source.detail, "url": metric.source.url},
            "note": metric.note, "accepted_units": sorted(metric.units),
            "disclaimer": "Classification thresholds from the cited source; not a diagnosis."}


# ---- Lab names of the panel metrics (automatic assignment on acceptance) --------------------
#
# The names under which German and English laboratories print the panel tests, compared after
# normalize_name(). A whole-name match only (no substring: "LDL/HDL-Quotient" is not LDL), and
# the line's unit must be one the metric accepts. Names that do not say which of two assays
# they are (plain glucose is not necessarily fasting; plain CRP is not hs-CRP) are never
# assigned automatically: the person decides (AMBIGUOUS_NAMES).

LAB_NAMES: dict[str, tuple[str, ...]] = {
    "lab.hba1c": (
        "hba1c", "hb a1c", "hba1c ifcc", "hba1c ngsp", "hba1c dcct", "hba1c dcct ngsp", "hba1c hplc",
        "haemoglobin a1c", "hemoglobin a1c", "haemoglobin a1c ifcc", "glykohaemoglobin", "glykohaemoglobin a1c",
        "glykiertes haemoglobin", "glykiertes haemoglobin a1c", "glycated haemoglobin", "glycated hemoglobin",
        "glycohemoglobin", "glycosylated hemoglobin", "a1c"),
    "lab.glucose_fasting": (
        "glukose nuechtern", "glucose nuechtern", "nuechternglukose", "nuechternglucose", "nuechtern glukose",
        "nuechtern glucose", "nuechternblutzucker", "blutzucker nuechtern", "nuechtern blutzucker",
        "glukose nuechtern venoes", "glucose nuechtern venoes", "fasting glucose", "glucose fasting",
        "fasting plasma glucose", "fasting blood glucose", "fasting blood sugar", "fpg"),
    "lab.cholesterol_ldl": (
        "ldl", "ldl c", "ldl chol", "ldl cholesterin", "ldl cholesterol", "ldl cholesterin berechnet",
        "ldl cholesterin direkt", "ldl cholesterin gemessen", "ldl cholesterin friedewald", "ldl cholesterin sampson",
        "ldl cholesterin martin hopkins", "ldl cholesterol calculated", "ldl cholesterol direct",
        "ldl cholesterol measured", "ldl friedewald", "ldl berechnet", "ldl direkt", "berechnetes ldl cholesterin",
        "low density lipoprotein cholesterol"),
    "lab.cholesterol_total": (
        "cholesterin", "cholesterin gesamt", "gesamtcholesterin", "gesamt cholesterin", "chol gesamt",
        "gesamt chol", "cholesterol", "cholesterol total", "total cholesterol", "cholesterol gesamt",
        "serum cholesterol"),
    "lab.cholesterol_hdl": (
        "hdl", "hdl c", "hdl chol", "hdl cholesterin", "hdl cholesterol", "hdl cholesterin direkt",
        "high density lipoprotein cholesterol"),
    "lab.cholesterol_non_hdl": (
        "non hdl", "non hdl c", "non hdl cholesterin", "non hdl cholesterol", "nicht hdl cholesterin",
        "nicht hdl", "non hdl chol"),
    "lab.triglycerides": (
        "triglyceride", "triglyzeride", "triglyceride gesamt", "triglycerides", "triglyceride nuechtern",
        "triglyzeride nuechtern", "tg", "trigl", "triacylglyceride"),
    "lab.egfr": (
        "egfr", "gfr", "egfr ckd epi", "gfr ckd epi", "egfr ckd epi 2009", "egfr ckd epi 2021", "egfr nach ckd epi",
        "gfr nach ckd epi", "gfr ckd epi 2021", "gfr ckd epi 2009", "egfr kreatinin", "egfr krea", "egfr creatinine",
        "egfr cr", "ckd epi egfr", "egfr mdrd", "gfr mdrd", "egfr nach mdrd", "gfr geschaetzt", "geschaetzte gfr",
        "glomerulaere filtrationsrate", "glomerulaere filtrationsrate geschaetzt", "estimated gfr",
        "estimated glomerular filtration rate"),
    "lab.uacr": (
        "uacr", "acr", "albumin kreatinin quotient", "albumin kreatinin ratio", "albumin creatinine ratio",
        "albumin kreatinin verhaeltnis", "albumin krea quotient", "albumin kreatinin quotient im urin",
        "mikroalbumin kreatinin quotient", "mikroalbumin kreatinin ratio", "microalbumin creatinine ratio",
        "urine albumin creatinine ratio", "albumin kreatinin"),
    "lab.crp_hs": (
        "hs crp", "hscrp", "crp hs", "crp hochsensitiv", "hochsensitives crp", "crp high sensitive",
        "high sensitivity crp", "high sensitive crp", "crp ultrasensitiv", "us crp", "crp us", "crp hochsensitiv cardio",
        "cardio crp", "hs c reaktives protein", "c reaktives protein hochsensitiv"),
}

# Names a person must decide: (the panel metric it may be, why it is not assigned automatically).
AMBIGUOUS_NAMES: dict[str, tuple[str, str]] = {
    **{name: ("lab.glucose_fasting", "The name does not say the sample was taken fasting; the graph is fasting glucose.")
       for name in ("glukose", "glucose", "blutzucker", "blutglukose", "blood glucose", "plasma glucose", "glukose venoes",
                    "glucose venoes", "glukose kapillaer", "glukose plasma", "glucose plasma")},
    **{name: ("lab.crp_hs", "Standard CRP is a different assay from hs-CRP; the graph is hs-CRP.")
       for name in ("crp", "c reaktives protein", "c reactive protein", "crp quantitativ")},
}

# Specimen words a lab may append or prepend to a name ("Cholesterin i.S.", "Glukose (Plasma)").
_SPECIMEN_WORDS = ("im serum", "i s", "serum", "s", "im plasma", "i p", "plasma", "p", "edta", "edta blut", "vollblut",
                   "im urin", "i u", "urin", "spontanurin", "u", "urine")
URINE_WORDS = frozenset({"im urin", "i u", "urin", "spontanurin", "u", "urine"})
URINE_METRICS = frozenset({"lab.uacr"})


def normalize_name(name: str | None) -> tuple[str, frozenset[str]]:
    """A comparable form of a printed test name, and the specimen words removed from it:
    case folded, umlauts as ae/oe/ue, punctuation as spaces, specimen words at either end dropped."""
    text = (name or "").casefold()
    for umlaut, plain in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(umlaut, plain)
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    removed: set[str] = set()
    changed = True
    while changed and text:
        changed = False
        for word in sorted(_SPECIMEN_WORDS, key=len, reverse=True):
            if text.endswith(" " + word):
                text, changed = text[: -len(word) - 1].strip(), True
            elif text.startswith(word + " "):
                text, changed = text[len(word) + 1:].strip(), True
            if changed:
                removed.add(word)
                break
    return text, frozenset(removed)


_BY_NAME = {name: key for key, names in LAB_NAMES.items() for name in names}


def name_rule(name: str | None) -> tuple[str | None, str | None]:
    """``(metric, None)`` for a known panel test name, ``(candidate, why)`` for an ambiguous
    one, ``(None, None)`` otherwise (compared after normalize_name)."""
    normalized, _ = normalize_name(name)
    if normalized in _BY_NAME:
        return _BY_NAME[normalized], None
    if normalized in AMBIGUOUS_NAMES:
        return AMBIGUOUS_NAMES[normalized]
    return None, None


def unit_fits(metric_key: str, unit: str | None) -> bool:
    """Whether a printed unit is one the panel metric accepts (metrics outside the panel: yes)."""
    metric = BY_KEY.get(metric_key)
    return metric is None or (normalize_unit(unit) or "") in metric.units
