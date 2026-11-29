"""Intake proposal model and extraction (no database; synthetic documents only).

Extraction tests run the real tools (pdftotext, pdftoppm, tesseract) that the test image
installs, on files generated here: a PDF with a text layer, a scanned PDF and a photo
(rendered with Pillow), and Markdown.
"""

from __future__ import annotations

import copy
import io
import shutil

import pytest
from PIL import Image, ImageDraw, ImageFont

from health_assist.intake import extract, model

# A synthetic proposal and its hash as computed by the legacy intake service
# (app.intake.models.proposal_hash) for the same input: retained proposals re-hash.
LEGACY_INPUT = {
    "document_type": "pharmacy_receipt", "document_date": "2024-03-05", "title": "Synthetic receipt",
    "summary": "Synthetic.",
    "patient_name": {"page": 1, "source_text": "Name: ALEX. EXAMPLE", "name": "Alex Example",
                     "normalization": "user_authorized_partial_match"},
    "medications": [{"page": 1, "source_text": "Examplol 5 mg", "drug_name": "Examplol", "strength": "5 mg",
                     "start_date": "2024-03-04"}],
    "pharmacy": {"page": 1, "source_text": "Total 12.50", "sale_date": "2024-03-05", "currency": "EUR",
                 "currency_source": "explicit_document", "total_price": "12.50",
                 "items": [{"page": 1, "source_text": "Examplol 12.50", "product_name": "Examplol", "quantity": "1",
                            "line_total": "12.50"}]},
    "laboratories": [{"page": 1, "source_text": "Marker <4.2 mmol/L", "test_name": "Marker", "result_text": "<4.2",
                      "unit": "mmol/L", "specimen": "Serum"}],
    "clarifications": ["Synthetic question?"],
}
LEGACY_SHA256 = "783dbe085a7ee8d3a8b89d158c22b620e550481d5af17ae9b9b7275f346ec10f"
PAGE = "Name: ALEX. EXAMPLE\nExamplol 5 mg\nMarker <4.2 mmol/L Serum\nExamplol 12.50\nTotal 12.50"

needs_ocr = pytest.mark.skipif(not all(shutil.which(t) for t in ("tesseract", "pdftotext", "pdftoppm", "pdfinfo")),
                               reason="needs poppler-utils and tesseract (tests/backend/run_backend_tests.sh)")


# ---- Model and hash ------------------------------------------------------------------------

def test_hash_matches_the_legacy_service():
    proposal = model.IntakeProposal.model_validate(LEGACY_INPUT)
    assert model.proposal_hash(proposal) == LEGACY_SHA256
    stored = model.payload(proposal)
    assert "method" not in stored["laboratories"][0]  # absent lab context is omitted, not null
    assert model.stored_hash_matches(stored, LEGACY_SHA256)
    tampered = copy.deepcopy(stored)
    tampered["laboratories"][0]["result_text"] = "4.2"
    assert not model.stored_hash_matches(tampered, LEGACY_SHA256)
    assert not model.stored_hash_matches({"not": "a proposal"}, LEGACY_SHA256)


def test_prepare_checks_quotes_and_labels_form_revisions():
    payload, sha = model.prepare(LEGACY_INPUT, [PAGE])
    assert payload["extraction_model"] == "agent-configured-model"
    # The name rule records its caveat, which changes the hash compared with the raw input.
    assert model.NAME_NORMALIZATION_NOTE in payload["patient_name"]["uncertainties"] and sha != LEGACY_SHA256
    form, form_sha = model.prepare(LEGACY_INPUT, [PAGE], model.FORM_MODEL)
    assert form["extraction_model"] == "human_form" and form_sha != sha
    with pytest.raises(model.ProposalInvalid, match="verbatim on page 1"):
        model.prepare(LEGACY_INPUT, ["a page without the quotes"])
    with pytest.raises(model.ProposalInvalid, match="verbatim on page 1"):
        model.prepare(LEGACY_INPUT, [])
    context = copy.deepcopy(LEGACY_INPUT)
    context["laboratories"][0]["method"] = "Photometry"
    with pytest.raises(model.ProposalInvalid, match="laboratory method must appear literally"):
        model.prepare(context, [PAGE])


def test_currency_defaults_are_marked():
    receipt = copy.deepcopy(LEGACY_INPUT)
    receipt["pharmacy"].update(currency=None, currency_source=None)
    payload, _ = model.prepare(receipt, [PAGE])
    assert (payload["pharmacy"]["currency"], payload["pharmacy"]["currency_source"]) == ("EUR", "default_eur")
    assert model.DEFAULT_CURRENCY_CLARIFICATION in payload["clarifications"]
    assert model.DEFAULT_CURRENCY_CLARIFICATION in payload["pharmacy"]["uncertainties"]
    receipt["pharmacy"]["currency_source"] = "ambiguous_symbol"
    payload, _ = model.prepare(receipt, [PAGE])
    assert payload["pharmacy"]["currency"] is None and model.AMBIGUOUS_CURRENCY_CAVEAT in payload["clarifications"]


@pytest.mark.parametrize("change, rule", [
    (lambda p: p["medications"][0].update(indication_text="pain"), "indication text requires"),
    (lambda p: p["medications"][0].update(end_date="2024-01-01"), "end date precedes start date"),
    (lambda p: p["pharmacy"].update(currency_source="ambiguous_symbol"), "ambiguous currency symbol"),
    (lambda p: p.update(document_type="diagnosis"), "document_type"),
    (lambda p: p.update(extra_field="x"), "extra_field"),
    (lambda p: p["laboratories"][0].update(page=31), "page"),
])
def test_model_rules(change, rule):
    proposal = copy.deepcopy(LEGACY_INPUT)
    change(proposal)
    with pytest.raises(model.ProposalInvalid, match=rule) as caught:
        model.prepare(proposal, [PAGE])
    assert "Examplol" not in str(caught.value)  # messages never echo document content


# ---- Media type ----------------------------------------------------------------------------

def test_media_type_and_file_names():
    assert extract.media_type(b"%PDF-1.4 ...", "scan.pdf") == "application/pdf"
    assert extract.media_type(b"\x89PNG\r\n\x1a\nxxxx", "photo") == "image/png"
    assert extract.media_type(b"\xff\xd8\xff\xe0", "photo.jpeg") == "image/jpeg"
    assert extract.media_type("# Befund\nWert 4,2".encode(), "notes.MD") == "text/markdown"
    for data, name in ((b"PK\x03\x04", "letter.docx"), (b"plain text", "notes.txt"), (b"", "empty.pdf"),
                       (b"%PDF-" + b"0" * extract.MAX_BYTES, "big.pdf"), (b"\x89PNG\r\n\x1a\n", "fake.md")):
        with pytest.raises(extract.ExtractionFailed):
            extract.media_type(data, name)
    assert extract.safe_filename("../../etc/passwd") == "passwd"
    assert extract.safe_filename("C:\\scans\\lab\x00.pdf") == "lab_.pdf"
    assert extract.safe_filename("  ") == "upload" and len(extract.safe_filename("a" * 300 + ".pdf")) == 255


def test_markdown_sections():
    text = ("x" * 29999 + "\n") * 2
    result = extract.extract(text.encode(), "text/markdown")
    assert result["method"] == "markdown_text" and len(result["pages"]) == 2 and "".join(result["pages"]) == text
    for bad, code in ((b"\x00binary", "unreadable"), (b"   \n", "unreadable"),
                      (("y" * (extract.MAX_PAGES * extract.MAX_PAGE_CHARACTERS + 1)).encode(), "too_much_text")):
        with pytest.raises(extract.ExtractionFailed) as caught:
            extract.extract(bad, "text/markdown")
        assert caught.value.code == code


# ---- PDF and image extraction ---------------------------------------------------------------

def text_pdf(lines_per_page: list[list[str]]) -> bytes:
    """A minimal PDF with a Helvetica text layer (one page per list)."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None,
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in lines_per_page:
        stream = "BT /F1 18 Tf 72 720 Td " + " ".join(f"({line}) Tj 0 -24 Td" for line in lines) + " ET"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        content = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content} 0 R "
                       "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def text_image(lines: list[str], size=(1400, 500)) -> Image.Image:
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=56)
    for index, line in enumerate(lines):
        draw.text((60, 60 + index * 110), line, fill="black", font=font)
    return image


def encoded(image: Image.Image, fmt: str, **options) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


@needs_ocr
def test_pdf_text_layer():
    result = extract.extract(text_pdf([["SYNTHETIC LAB REPORT", "Marker 4.2 mmol/L"], ["Second page 7"]]),
                             "application/pdf")
    assert result["method"] == "pdf_text" and len(result["pages"]) == 2
    assert "Marker 4.2 mmol/L" in result["pages"][0] and "Second page 7" in result["pages"][1]


@needs_ocr
def test_scanned_pdf_and_photo_use_ocr():
    scan = text_image(["SYNTHETIC REPORT", "Marker 42"])
    result = extract.extract(encoded(scan, "PDF", resolution=150), "application/pdf")
    assert result["method"] == "local_ocr" and "SYNTHETIC" in result["pages"][0].upper()
    photo = extract.extract(encoded(scan.rotate(0), "JPEG", quality=95), "image/jpeg")
    assert photo["method"] == "local_ocr" and "REPORT" in photo["pages"][0].upper()


@needs_ocr
def test_refused_pdfs_and_images():
    pages = [text_image([f"Page {n}"], size=(300, 200)) for n in range(extract.MAX_PAGES + 1)]
    too_many = encoded(pages[0], "PDF", save_all=True, append_images=pages[1:])
    for data, media, code in ((too_many, "application/pdf", "too_many_pages"),
                              (b"%PDF-1.4 not really a pdf", "application/pdf", "extraction_error"),
                              (encoded(Image.new("RGB", (400, 300), "white"), "PNG"), "image/png", "unreadable"),
                              (b"\x89PNG\r\n\x1a\ncorrupt", "image/png", "unreadable"),
                              (b"anything", "application/zip", "unsupported_file")):
        with pytest.raises(extract.ExtractionFailed) as caught:
            extract.extract(data, media)
        assert caught.value.code == code, media


@needs_ocr
def test_isolated_extraction_matches_and_reports_codes_only():
    pdf = text_pdf([["Isolated synthetic text"]])
    assert extract.media_type(pdf, "isolated.pdf") == "application/pdf"
    assert extract.isolated_extract(pdf, "application/pdf") == extract.extract(pdf, "application/pdf")
    with pytest.raises(extract.ExtractionFailed) as caught:
        extract.isolated_extract(b"%PDF-1.4 broken", "application/pdf")
    assert caught.value.code == "extraction_error"
