"""The intake proposal: a draft of structured facts from one upload (clinical.md §9).

The model, its JSON form and its hash are the ones the retained proposals were written
with, so a stored payload re-validates and re-hashes to its stored ``sha256``:

    proposal_hash(IntakeProposal.model_validate(payload)) == stored sha256

Rules the model enforces (evidence, not diagnosis):

* every medication, pharmacy sale and item, laboratory line and patient name quotes its
  ``source_text`` verbatim from one page of the OCR text or, with ``quote_source:
  "transcription"``, of the page transcription read from the image (version
  ``transcription_version``); laboratory context (specimen, method, laboratory, accession)
  must appear literally on that page (``validate_evidence``). Both fields are omitted from
  the JSON form when absent, so retained proposals keep their hashes;
* unknown values stay null; an indication needs an explicit source attribution;
* a pharmacy sale without a printed currency gets the documented ``EUR`` default, recorded
  as an uncertainty and a clarification; an ambiguous symbol stays unknown (``normalize``).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DOCUMENT_TYPES = ("laboratory", "prescription", "pharmacy_receipt", "other")
MAX_PAGES = 30
DEFAULT_CURRENCY_CLARIFICATION = ("Currency is not specified in the document; EUR is the system default and is not "
                                  "verified source evidence.")
AMBIGUOUS_CURRENCY_CAVEAT = "Currency symbol is ambiguous; currency remains unknown and is not defaulted."
NAME_NORMALIZATION_NOTE = ("Patient name normalized from recognizable OCR fragments under the user-authorized rule; "
                           "see exact quoted source text.")
FORM_MODEL = "human_form"
CLARIFICATIONS_MAX = 20


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _omit_none(value) -> bool:
    return value is None


class Evidence(StrictModel):
    page: int = Field(ge=1, le=MAX_PAGES, strict=True)
    source_text: str = Field(min_length=1, max_length=3000)
    uncertainties: list[str] = Field(default_factory=list, max_length=20)
    # Absent: the quote is from the OCR text; "transcription": from the page transcription.
    quote_source: Literal["transcription"] | None = Field(default=None, exclude_if=_omit_none)


class PatientNameCandidate(Evidence):
    name: str = Field(min_length=1, max_length=200)
    normalization: Literal["source_exact", "user_authorized_partial_match"]

    @model_validator(mode="after")
    def authorized_name_normalization(self):
        if self.normalization == "source_exact" and self.name != self.source_text.strip():
            raise ValueError("source_exact patient name must match the quoted text")
        if self.normalization == "user_authorized_partial_match":
            source = re.sub(r"[^a-z]", "", self.source_text.casefold())
            name_parts = re.findall(r"[a-z]+", self.name.casefold())
            if len(name_parts) < 2 or not all(part in source for part in name_parts):
                raise ValueError("each name component must be recognizable in the quoted source text")
        return self


class MedicationCandidate(Evidence):
    drug_name: str = Field(min_length=1, max_length=300)
    strength: str | None = Field(default=None, max_length=100)
    formulation: str | None = Field(default=None, max_length=100)
    dose: str | None = Field(default=None, max_length=100)
    route: str | None = Field(default=None, max_length=100)
    schedule_text: str | None = Field(default=None, max_length=2000)
    start_date: date | None = None
    end_date: date | None = None
    indication_text: str | None = Field(default=None, max_length=1000)
    indication_source: Literal["explicit_document", "patient_reported", "not_documented"] = "not_documented"

    @model_validator(mode="after")
    def consistent_instruction(self):
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end date precedes start date")
        if (self.indication_text is None) != (self.indication_source == "not_documented"):
            raise ValueError("indication text requires explicit source attribution; unknown indication remains null")
        return self


class PharmacyItem(Evidence):
    product_name: str = Field(min_length=1, max_length=300)
    quantity: Decimal | None = Field(default=None, gt=0, le=10000, allow_inf_nan=False)
    unit_price: Decimal | None = Field(default=None, ge=0, le=1000000, allow_inf_nan=False)
    line_total: Decimal | None = Field(default=None, ge=0, le=1000000, allow_inf_nan=False)


class PharmacyCandidate(Evidence):
    sale_date: date | None = None
    pharmacy_name: str | None = Field(default=None, max_length=300)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    currency_source: Literal["explicit_document", "default_eur", "ambiguous_symbol"] | None = None
    total_price: Decimal | None = Field(default=None, ge=0, le=1000000, allow_inf_nan=False)
    items: list[PharmacyItem] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def consistent_currency_source(self):
        if self.currency_source == "ambiguous_symbol" and self.currency is not None:
            raise ValueError("ambiguous currency symbol must not be converted to a currency code")
        if self.currency_source == "default_eur" and self.currency != "EUR":
            raise ValueError("default currency source requires EUR")
        if self.currency_source == "explicit_document" and self.currency is None:
            raise ValueError("explicit document currency source requires a currency code")
        return self


class LabCandidate(Evidence):
    test_name: str = Field(min_length=1, max_length=300)
    collection_date: date | None = None
    result_text: str = Field(min_length=1, max_length=100)
    unit: str | None = Field(default=None, max_length=100)
    reference_text: str | None = Field(default=None, max_length=500)
    # Omitted from the JSON form when absent (as in the retained proposals, so hashes match).
    specimen: str | None = Field(default=None, max_length=200, exclude_if=_omit_none,
                                 description="Exact source-page specimen text; never infer from assay name.")
    method: str | None = Field(default=None, max_length=200, exclude_if=_omit_none,
                               description="Exact source-page analytical method; absent remains unknown.")
    laboratory: str | None = Field(default=None, max_length=200, exclude_if=_omit_none,
                                   description="Exact source-page laboratory name, not a guessed provider.")
    accession: str | None = Field(default=None, max_length=200, exclude_if=_omit_none,
                                  description="Exact source-page accession/specimen identifier; never construct "
                                              "from date/lab.")


class IntakeProposal(StrictModel):
    document_type: Literal["laboratory", "prescription", "pharmacy_receipt", "other"]
    document_date: date | None = None
    title: str = Field(min_length=1, max_length=300)
    summary: str = Field(max_length=6000)
    patient_name: PatientNameCandidate | None = None
    medications: list[MedicationCandidate] = Field(default_factory=list, max_length=50)
    pharmacy: PharmacyCandidate | None = None
    # 600 lines: a lab history table (e.g. 56 tests x 9 dates); the stored payload must stay
    # within 256 KiB (the database refuses larger ones).
    laboratories: list[LabCandidate] = Field(default_factory=list, max_length=600)
    clarifications: list[str] = Field(default_factory=list, max_length=CLARIFICATIONS_MAX)
    extraction_model: str = Field(default="agent-configured-model", max_length=200)
    # The transcription version the "transcription" quotes come from (absent: none used).
    transcription_version: int | None = Field(default=None, ge=1, strict=True, exclude_if=_omit_none)


class ProposalInvalid(ValueError):
    """The proposal does not fit the model or its evidence (message names the rule, never content)."""


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def payload(proposal: IntakeProposal) -> dict:
    """The stored JSON form."""
    return proposal.model_dump(mode="json")


def proposal_hash(proposal: IntakeProposal) -> str:
    return hashlib.sha256(canonical(payload(proposal)).encode()).hexdigest()


def stored_hash_matches(stored_payload: dict, stored_sha256: str) -> bool:
    """Re-verify a stored proposal: it validates and re-hashes to its stored hash."""
    try:
        return proposal_hash(IntakeProposal.model_validate(stored_payload)) == stored_sha256
    except ValueError:
        return False


def _append_once(values: list[str], text: str, what: str) -> None:
    if text not in values:
        if len(values) >= 20:
            raise ProposalInvalid(f"cannot retain the {what}: limit of 20 reached")
        values.append(text)


def normalize(proposal: IntakeProposal) -> IntakeProposal:
    """Apply the documented defaults and caveats (in place; returns the proposal)."""
    if proposal.patient_name and proposal.patient_name.normalization == "user_authorized_partial_match":
        _append_once(proposal.patient_name.uncertainties, NAME_NORMALIZATION_NOTE, "name-normalization note")
    pharmacy = proposal.pharmacy
    if pharmacy and pharmacy.currency is None:
        if pharmacy.currency_source == "ambiguous_symbol":
            _append_once(pharmacy.uncertainties, AMBIGUOUS_CURRENCY_CAVEAT, "ambiguous-currency uncertainty")
            _append_once(proposal.clarifications, AMBIGUOUS_CURRENCY_CAVEAT, "ambiguous-currency clarification")
        else:
            pharmacy.currency, pharmacy.currency_source = "EUR", "default_eur"
            _append_once(pharmacy.uncertainties, DEFAULT_CURRENCY_CLARIFICATION, "default-currency uncertainty")
            _append_once(proposal.clarifications, DEFAULT_CURRENCY_CLARIFICATION, "default-currency clarification")
    elif pharmacy and pharmacy.currency_source is None:
        pharmacy.currency_source = "explicit_document"
    return proposal


def validate_evidence(proposal: IntakeProposal, pages: list[str], transcription: list[str] | None = None) -> None:
    """Every quote appears verbatim on its page of the OCR text or, when marked, of the
    transcription; lab context appears literally on the same page."""
    evidence: list[Evidence] = [*proposal.medications, *proposal.laboratories]
    if proposal.patient_name:
        evidence.append(proposal.patient_name)
    if proposal.pharmacy:
        evidence.extend([proposal.pharmacy, *proposal.pharmacy.items])

    def page_text(candidate: Evidence) -> str:
        if candidate.quote_source == "transcription":
            if transcription is None or proposal.transcription_version is None:
                raise ProposalInvalid("a quote from the transcription needs the current transcription_version")
            layer, name = transcription, "transcription"
        else:
            layer, name = pages, "OCR text"
        if candidate.page > len(layer):
            raise ProposalInvalid(f"a quote does not appear verbatim on page {candidate.page} ({name})")
        return layer[candidate.page - 1]

    for candidate in evidence:
        if candidate.source_text not in page_text(candidate):
            where = "transcription" if candidate.quote_source == "transcription" else "OCR text"
            raise ProposalInvalid(f"a quote does not appear verbatim on page {candidate.page} ({where})")
    for candidate in proposal.laboratories:
        text = page_text(candidate)
        for name in ("specimen", "method", "laboratory", "accession"):
            value = getattr(candidate, name)
            if value is not None and (not value.strip() or value not in text):
                raise ProposalInvalid(f"laboratory {name} must appear literally on page {candidate.page}")


def prepare(raw: dict, pages: list[str], extraction_model: str | None = None,
            transcription: tuple[int, list[str]] | None = None) -> tuple[dict, str]:
    """Validate, normalize and check a submitted proposal against the page text.
    Returns ``(payload, sha256)``. ``extraction_model`` overrides the submitted label
    (the web form records ``human_form``). ``transcription`` is the current
    ``(version, pages)``; a proposal quoting it without naming a version gets this one."""
    if not isinstance(raw, dict):
        raise ProposalInvalid("a proposal is a JSON object")
    if extraction_model is not None:
        raw = {**raw, "extraction_model": extraction_model}
    if transcription is not None and raw.get("transcription_version") is None and _quotes_transcription(raw):
        raw = {**raw, "transcription_version": transcription[0]}
    try:
        proposal = IntakeProposal.model_validate(raw)
    except ValueError as exc:
        raise ProposalInvalid(_first_error(exc)) from None
    normalize(proposal)
    if proposal.transcription_version is not None and (transcription is None
                                                       or proposal.transcription_version != transcription[0]):
        raise ProposalInvalid("transcription_version is not the current transcription")
    validate_evidence(proposal, pages, transcription[1] if transcription else None)
    return payload(proposal), proposal_hash(proposal)


def _quotes_transcription(raw: dict) -> bool:
    lines = [*(raw.get("medications") or []), *(raw.get("laboratories") or [])]
    for key in ("patient_name", "pharmacy"):
        if isinstance(raw.get(key), dict):
            lines.append(raw[key])
    if isinstance(raw.get("pharmacy"), dict):
        lines.extend(raw["pharmacy"].get("items") or [])
    return any(isinstance(line, dict) and line.get("quote_source") == "transcription" for line in lines)


def _first_error(exc: ValueError) -> str:
    """The location and rule of the first validation error, without the offending value."""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        first = errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "proposal"
        return f"{where}: {first.get('msg', 'invalid')}"
    return "invalid proposal"
