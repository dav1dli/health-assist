"""Draft from a table: read a lab history table of an upload's page text into lab lines
(one per test and date), deterministically (docs/spec/clinical-stats.md, "Draft from table").

The table is found by its heading (e.g. "Complete Combined Table"): the first table after a
line containing the heading text. Rows are Markdown pipe rows (``| a | b |``) or tab-separated
rows; a separator row (``|---|``) and repeated header rows are skipped; the table ends at the
first line that is not a table row, or at a blank line unless the table continues with a repeated
header (a table split by OCR or by a page boundary). Columns are recognized by their header: the first column is the test,
a header with "reference"/"referenz"/"norm" the reference text, "unit"/"einheit" the unit, and
every header that is a date (``31.10.2019``, ``31.10.19``, ``2019-10-31``) a measurement date.

Rows are pipe rows with or without the outer pipes (``Hba1C | < 6.5 | % | 6.2 (+) |``) or
tab-separated rows. Each non-empty cell under a date becomes one lab line: ``result_text`` as
written, ``collection_date`` from the column, unit and reference from the row, and
``source_text`` the row as written (verbatim on its page, so the proposal's quote check passes).
Empty cells and placeholders (``-``, ``--``, ``—``, ``n.b.``, ``n/a``) are no measurement. A
bracketed marker after the value (``(+)``, ``(-)``, ``(++)``, ``(!)``, ``(*)``, ``(H)``,
``(L)``) is taken off the value; the quote keeps it and the line records that it was removed and
that its meaning is not known. Nothing is converted or guessed; problems are reported in
``issues`` and become open questions of the draft.
"""

from __future__ import annotations

import re
from datetime import date

from . import model

DATE_FORMATS = (
    (re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$"), lambda m: date(int(m[3]), int(m[2]), int(m[1]))),
    (re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{2})$"), lambda m: date(2000 + int(m[3]), int(m[2]), int(m[1]))),
    (re.compile(r"^(\d{4})-(\d{2})-(\d{2})$"), lambda m: date(int(m[1]), int(m[2]), int(m[3]))),
)
EMPTY = {"", "-", "--", "---", "–", "—", "n.b.", "nb", "n/a", "na", "/", "x"}
MARKER = re.compile(r"^(?P<value>.*?\S)\s*\((?P<marker>\+\+?|--?|!|\*|[hHlL])\)\s*$")
MAX_LINES = 600


def _cells(line: str) -> list[str] | None:
    text = line.rstrip("\n")
    if text.count("|") >= 2:  # a pipe row, with or without the outer pipes
        inner = text.strip()
        if inner.startswith("|"):
            inner = inner[1:]
        if inner.endswith("|"):
            inner = inner[:-1]
        return [cell.strip() for cell in inner.split("|")]
    if "\t" in text:
        return [cell.strip() for cell in text.split("\t")]
    return None


def _is_separator(cells: list[str]) -> bool:
    return all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells if cell) and any(cells)


def _plain(cell: str) -> str:
    return re.sub(r"^\*\*(.*)\*\*$", r"\1", cell.strip()).strip()


def parse_date(text: str) -> date | None:
    value = _plain(text)
    for pattern, build in DATE_FORMATS:
        match = pattern.match(value)
        if match:
            try:
                return build(match)
            except ValueError:
                return None
    return None


def read_table(pages: list[str], heading: str) -> dict:
    """``{found, page, columns, rows, lines, issues}``; ``lines`` are lab line dicts of the
    proposal model (page, source_text, test_name, result_text, unit, reference_text,
    collection_date)."""
    needle = heading.strip().lower()
    issues: list[str] = []
    located = None
    for page_index, page in enumerate(pages):
        lines = page.split("\n")
        for line_index, line in enumerate(lines):
            if needle and needle in line.lower():
                located = (page_index, line_index)
                break
        if located:
            break
    if not located or not needle:
        return {"found": False, "page": None, "columns": None, "rows": [], "lines": [],
                "issues": [f"no line contains “{heading.strip()}”"]}

    # Walk forward from the heading (across page boundaries) to the first table row.
    header: list[str] | None = None
    columns = None
    rows: list[dict] = []
    out: list[dict] = []
    started = False
    after_blank = False
    page_index, line_index = located
    position = (page_index, line_index + 1)
    while position[0] < len(pages):
        page_lines = pages[position[0]].split("\n")
        if position[1] >= len(page_lines):
            position = (position[0] + 1, 0)
            continue
        raw = page_lines[position[1]]
        number = position
        position = (position[0], position[1] + 1)
        cells = _cells(raw)
        if cells is None:
            if started:
                if raw.strip():
                    break  # the table ended
                after_blank = True
            continue
        if _is_separator(cells):
            continue
        repeated_header = header is not None and [c.lower() for c in cells] == [h.lower() for h in header]
        if after_blank and not repeated_header:
            break  # a blank line ended the table; what follows is other text
        after_blank = False
        if header is None:
            header = cells
            columns = _columns(header, issues)
            started = True
            if columns is None:
                break
            continue
        if repeated_header:
            continue  # a repeated header (a table split by OCR or pages)
        row = _row(cells, columns, raw, number[0] + 1, issues)
        if row:
            rows.append(row)
            out.extend(row.pop("_lines"))
    if header is None:
        issues.append("no table rows after the heading")
    markers = sorted({v["marker"] for r in rows for v in r["values"] if v["marker"]})
    if markers:
        count = sum(1 for r in rows for v in r["values"] if v["marker"])
        issues.append(f"{count} values carried a marker ({', '.join('(' + m + ')' for m in markers)}), removed from the "
                      "value and kept in the quote: what does it mean?")
    if len(out) > MAX_LINES:
        issues.append(f"{len(out)} values; a draft holds at most {MAX_LINES}: the rest is left out")
        out = out[:MAX_LINES]
    return {"found": header is not None, "page": located[0] + 1,
            "columns": None if columns is None else {
                "test": header[columns["test"]], "unit": header[columns["unit"]] if columns["unit"] is not None else None,
                "reference": header[columns["reference"]] if columns["reference"] is not None else None,
                "dates": [d.isoformat() for _, d in columns["dates"]]},
            "rows": rows, "lines": out, "issues": issues}


def _columns(header: list[str], issues: list[str]) -> dict | None:
    lowered = [_plain(cell).lower() for cell in header]
    dates = [(i, d) for i, cell in enumerate(header) if (d := parse_date(cell))]
    if not dates:
        issues.append("no column header is a date (expected e.g. 31.10.2019)")
        return None
    unit = next((i for i, cell in enumerate(lowered) if re.search(r"\b(unit|einheit|units)\b", cell)), None)
    reference = next((i for i, cell in enumerate(lowered) if re.search(r"(referen|\bnorm|\brange\b)", cell)), None)
    unknown = [header[i] for i in range(1, len(header))
               if i not in (unit, reference) and i not in {j for j, _ in dates} and header[i].strip()]
    if unknown:
        issues.append("columns not used: " + ", ".join(f"“{c}”" for c in unknown))
    return {"test": 0, "unit": unit, "reference": reference, "dates": dates}


def _row(cells: list[str], columns: dict, raw: str, page: int, issues: list[str]) -> dict | None:
    def cell(index):
        return _plain(cells[index]) if index is not None and index < len(cells) else ""
    test = cell(columns["test"])
    if not test:
        return None
    unit, reference = cell(columns["unit"]) or None, cell(columns["reference"]) or None
    source = raw.strip()
    values, lines = [], []
    for index, day in columns["dates"]:
        text = cell(index)
        if text.lower() in EMPTY:
            continue
        if len(text) > 100:
            issues.append(f"{test} on {day.isoformat()}: a value longer than 100 characters is left out")
            continue
        uncertainties = []
        marked = MARKER.match(text)
        if marked:
            uncertainties.append(f"printed “{text}”; marker removed, meaning unknown")
            text = marked["value"].strip()
        number = model_number(text)
        values.append({"date": day.isoformat(), "text": text, "plain_number": number,
                       "marker": marked["marker"] if marked else None})
        lines.append({"page": page, "source_text": source[:3000], "test_name": test[:300], "result_text": text,
                      "unit": unit[:100] if unit else None, "reference_text": reference[:500] if reference else None,
                      "collection_date": day.isoformat(), "uncertainties": uncertainties})
    if len(cells) < max(i for i, _ in columns["dates"]) + 1:
        issues.append(f"{test}: the row has fewer cells than the header; check the dates of its values")
    return {"test": test, "unit": unit, "reference": reference, "values": values, "_lines": lines}


def model_number(text: str) -> bool:
    """Whether Clinical stats would read the cell as a number (a plain number, optionally < or >)."""
    return bool(re.fullmatch(r"\s*(<=|>=|<|>|≤|≥)?\s*[0-9]+(?:[.,][0-9]+)?\s*", text))


def proposal(filename: str, heading: str, table: dict) -> dict:
    """The proposal a person reviews: one laboratory line per value, issues as open questions."""
    return {"document_type": "laboratory", "title": f"{filename}: {heading.strip()}"[:300], "summary": "",
            "document_date": None, "laboratories": table["lines"],
            "clarifications": [issue[:500] for issue in table["issues"][:model.CLARIFICATIONS_MAX]],
            "extraction_model": TABLE_MODEL}


TABLE_MODEL = "table_parser"
