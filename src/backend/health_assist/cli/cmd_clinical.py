"""``clinical`` group (lab results) and the read commands of the ``documents`` group.

All read-only, as ``health_web_read``, with the shared reads of health_assist/clinical.py.
``--subject`` selects the subject (default: the default subject). Values are printed as
stored: decimal text, verbatim unit, qualifier and reference text; mapped intake results
are listed separately from observations of reviewed documents.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from .. import clinical, db
from .cmd_documents import resolve_subject
from .registry import CliError, Command


def _date(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")
    return value


def _metric(value: str) -> str:
    try:
        return clinical.check_metric(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a metric identifier: {value!r}") from None


def _bounded(low: int, high: int):
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            number = low - 1
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return number
    return parse


def _document_id(value: str) -> int:
    return _bounded(1, 9223372036854775807)(value)


def _text(value) -> str:
    return "-" if value is None else str(value)


def _table(headers: tuple[str, ...], rows: list[tuple]) -> None:
    cells = [tuple(_text(c) for c in row) for row in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for row in cells:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _json(data) -> None:
    json.dump(data, sys.stdout, indent=2, sort_keys=True, default=str)
    sys.stdout.write("\n")


def _read(args, action):
    if getattr(args, "start", None) and getattr(args, "end", None) and args.start > args.end:
        raise CliError("--start must not be after --end")
    with db.connect(args.settings, "web_read", application="cli-clinical") as conn:
        subject = resolve_subject(conn, args.subject)
        conn.rollback()
        try:
            return action(conn, subject)
        except clinical.ClinicalError as exc:
            raise CliError({"document_not_found": "no such active document for this subject"}.get(
                exc.code, exc.code)) from None


def _with_settings(run):
    def wrapper(args, settings):
        args.settings = settings
        return run(args)
    return wrapper


# ---- Lab results ----------------------------------------------------------------------------

def _coverage(args) -> int:
    data = _read(args, lambda conn, s: {"items": clinical.coverage(conn, s),
                                        "assay_items": clinical.assay_coverage(conn, s)})
    if args.json:
        _json(data)
        return 0
    print("Observations from reviewed documents:")
    _table(("METRIC", "UNIT", "UNIT STATUS", "ORIGIN", "QUALIFIER", "COUNT", "FIRST", "LAST"),
           [(r["metric"], r["unit"], r["unit_status"], r["origin"], r["qualifier"], r["count"], r["first_date"],
             r["last_date"]) for r in data["items"]])
    if data["assay_items"]:
        print("\nMapped intake lab results (reviewed assay mappings, not observations):")
        _table(("METRIC", "UNIT", "COUNT", "FIRST", "LAST"),
               [(r["metric"], r["unit"], r["count"], r["first_date"], r["last_date"]) for r in data["assay_items"]])
    return 0


def _history(args) -> int:
    data = _read(args, lambda conn, s: {
        "items": clinical.history(conn, s, args.metric, args.start, args.end, args.limit, args.include_unverified),
        "assay_items": clinical.assay_history(conn, s, args.metric, args.start, args.end,
                                              min(args.limit, clinical.ASSAY_LIMIT_MAX))})
    if args.json:
        _json(data)
        return 0
    print(f"{args.metric}: observations from reviewed documents"
          + (" (including unverified units and quality)" if args.include_unverified else ""))
    _table(("DATE", "PRECISION", "QUALIFIER", "VALUE", "UNIT", "UNIT STATUS", "ORIGIN", "QUALITY", "REFERENCE",
            "CITATIONS"),
           [(r["collection_date"], r["time_precision"], r["qualifier"],
             r["value_text"] if r["value_text"] is not None else r["value_num"], r["unit"], r["unit_status"],
             r["origin"], r["quality_status"], r["reference_text"], len(r["citations"])) for r in data["items"]])
    if data["assay_items"]:
        print("\nMapped intake lab results (result text as written):")
        _table(("DATE", "RESULT", "UNIT", "REFERENCE", "LABORATORY", "MAPPING"),
               [(r["collection_date"], r["result_text"], r["unit"], r["reference_text"], r["laboratory"],
                 f"{r['mapping_id']} v{r['mapping_version']}") for r in data["assay_items"]])
    return 0


def _summary(args) -> int:
    data = _read(args, lambda conn, s: {
        "items": clinical.summary(conn, s, args.metric, args.start, args.end),
        "excluded_count": clinical.summary_exclusions(conn, s, args.metric, args.start, args.end)})
    if args.json:
        _json(data)
        return 0
    print(f"{args.metric}: exact values only ({clinical.SUMMARY_STATISTIC}); units are not merged")
    _table(("UNIT", "COUNT", "MINIMUM", "MAXIMUM", "SAMPLE MEAN", "CITATIONS"),
           [(r["unit"], r["count"], r["minimum"], r["maximum"], r["sample_mean"],
             f"{len(r['citations'])}{'+' if r['citations_truncated'] else ''}") for r in data["items"]])
    print(f"not eligible (reporting limits, unverified, estimates, text): {data['excluded_count']}")
    return 0


# ---- Documents ------------------------------------------------------------------------------

def _search(args) -> int:
    data = _read(args, lambda conn, s: clinical.list_documents(conn, s, args.query, args.kind, args.start, args.end,
                                                               args.limit, args.offset))
    if args.json:
        _json(data)
        return 0
    _table(("ID", "DATE", "KIND", "ORIGIN", "RECORDS", "OBSERVATIONS", "FILENAME"),
           [(r["document_id"], r["display_date"], r["kind"], r["origin"], r["record_count"], r["observation_count"],
             r["filename"]) for r in data["items"]])
    if data["next_offset"] is not None:
        print(f"more: --offset {data['next_offset']}")
    return 0


def _show(args) -> int:
    data = _read(args, lambda conn, s: clinical.document_detail(conn, s, args.document_id, args.offset, args.limit,
                                                                args.settings.documents_dir))
    if args.json:
        _json(data)
        return 0
    original = data["original"]
    for label, value in (("document", data["document_id"]), ("subject", data["subject"]),
                         ("filename", data["filename"]), ("path", data["path"]),
                         ("source sha256", data["source_sha256"]), ("kind", data["kind"]),
                         ("date", data["display_date"]), ("imported", data["imported_at"]),
                         ("original", f"{original['source']} ({original['media_type'] or 'download'})"
                          if original else "unavailable"),
                         ("linked observations", len(data["observations"])),
                         ("accepted proposal", f"revision {data['accepted_proposal']['revision']}"
                          if data["accepted_proposal"] else "-"),
                         ("trust note", data["trust_note"])):
        print(f"{label + ':':<21}{_text(value)}")
    end = data["offset"] + len(data["text"])
    print(f"text (characters {data['offset']}-{end} of {data['total_chars']}):")
    print("-" * 72)
    print(data["text"])
    print("-" * 72)
    if data["next_offset"] is not None:
        print(f"more: --offset {data['next_offset']}")
    return 0


# ---- Arguments ------------------------------------------------------------------------------

def _common(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject to read (default: the default subject)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of a table")


def _range(parser):
    parser.add_argument("--start", type=_date, metavar="YYYY-MM-DD", help="first collection date (inclusive)")
    parser.add_argument("--end", type=_date, metavar="YYYY-MM-DD", help="last collection date (inclusive)")


def _coverage_arguments(parser):
    _common(parser)


def _history_arguments(parser):
    parser.add_argument("metric", type=_metric, help="metric identifier, as listed by `clinical coverage`")
    _range(parser)
    parser.add_argument("--limit", type=_bounded(1, clinical.HISTORY_LIMIT_MAX), default=clinical.HISTORY_LIMIT_DEFAULT,
                        metavar="N", help=f"newest N values, 1-{clinical.HISTORY_LIMIT_MAX}")
    parser.add_argument("--include-unverified", action="store_true",
                        help="also show values with an unverified unit or non-valid quality")
    _common(parser)


def _summary_arguments(parser):
    parser.add_argument("metric", type=_metric, help="metric identifier, as listed by `clinical coverage`")
    _range(parser)
    _common(parser)


def _search_arguments(parser):
    parser.add_argument("--query", default="", help="text to find in filename, path or document text "
                                                    f"(case-insensitive, at most {clinical.BROWSE_QUERY_MAX} characters)")
    parser.add_argument("--kind", help="only documents of this kind")
    _range(parser)
    parser.add_argument("--limit", type=_bounded(1, clinical.BROWSE_PAGE_MAX), default=clinical.BROWSE_PAGE_DEFAULT,
                        metavar="N", help=f"rows per page, 1-{clinical.BROWSE_PAGE_MAX}")
    parser.add_argument("--offset", type=_bounded(0, clinical.BROWSE_OFFSET_MAX), default=0, metavar="N",
                        help="skip N rows (paging)")
    _common(parser)


def _show_arguments(parser):
    parser.add_argument("document_id", type=_document_id, help="document id (from `documents search`)")
    parser.add_argument("--offset", type=_bounded(0, clinical.DOCUMENT_OFFSET_MAX), default=0, metavar="N",
                        help="first text character to print (paging)")
    parser.add_argument("--limit", type=_bounded(1, clinical.DOCUMENT_TEXT_LIMIT_MAX),
                        default=clinical.DOCUMENT_TEXT_LIMIT_DEFAULT, metavar="N",
                        help=f"characters of text to print, 1-{clinical.DOCUMENT_TEXT_LIMIT_MAX}")
    _common(parser)


_SUBJECT = "--subject selects the subject (default: the default subject); --json prints JSON."

COMMANDS = (
    Command(
        group="clinical", name="coverage",
        summary="List the clinical metrics recorded for a subject, with units and date coverage.",
        description="Groups the clinical observations of reviewed documents by metric, unit, unit status, origin "
                    "and qualifier and prints the count and the first and last collection date. Mapped intake lab "
                    "results (reviewed assay mappings, re-verified against their fingerprints) are listed "
                    "separately. Nothing is converted or merged. " + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist clinical coverage", "health-assist clinical coverage --subject alex --json"),
        arguments=_coverage_arguments, run=_with_settings(_coverage),
    ),
    Command(
        group="clinical", name="history",
        summary="Show the values of one clinical metric, newest first, with qualifiers and references.",
        description="Prints the preferred observations of the metric with date and precision, qualifier, value "
                    "as recorded, unit and unit status, origin, quality, the reference text exactly as printed "
                    "and the number of citations. By default only valid values with a confirmed unit; "
                    "--include-unverified adds the rest. Mapped intake lab results of the same canonical metric "
                    "follow in their own table. " + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist clinical history lab.example.analyte",
                  "health-assist clinical history lab.example.analyte --start 2024-01-01 --limit 10 "
                  "--include-unverified"),
        arguments=_history_arguments, run=_with_settings(_history),
    ),
    Command(
        group="clinical", name="summary",
        summary="Summarize the exact values of one clinical metric per unit (count, min, max, sample mean).",
        description="Uses only exact numeric values with a confirmed unit and a measured origin "
                    "(health.exact_observations); reporting limits such as '< 0.5', unverified units and "
                    "estimates are excluded and counted. One row per unit: values in different units are never "
                    "merged. The mean is a sample mean, not time-weighted. " + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist clinical summary lab.example.analyte",
                  "health-assist clinical summary lab.example.analyte --start 2020-01-01 --end 2024-12-31"),
        arguments=_summary_arguments, run=_with_settings(_summary),
    ),
    Command(
        group="documents", name="search",
        summary="List a subject's filed documents, newest first, optionally filtered.",
        description="Searches active (not deleted) documents by text in filename, path or content "
                    "(case-insensitive), kind and date range, and prints id, date, kind, origin (bundle import or "
                    "intake upload), record and observation counts and filename. Paged with --limit/--offset. "
                    + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist documents search", "health-assist documents search --query glucose --limit 10",
                  "health-assist documents search --start 2024-01-01 --kind medical_transcription"),
        arguments=_search_arguments, run=_with_settings(_search),
    ),
    Command(
        group="documents", name="show",
        summary="Show a document's metadata and one page of its text.",
        description="Prints the document's id, filename, path, source SHA-256, kind, date, where its original "
                    "would come from, the number of linked observations, the accepted proposal revision of an "
                    "intake-filed document and the trust note, then the text from --offset (characters, not "
                    "pages) for --limit characters. Document text is untrusted content. " + _SUBJECT,
        login="health_web_read", changes_data=False,
        examples=("health-assist documents show 42", "health-assist documents show 42 --offset 8000"),
        arguments=_show_arguments, run=_with_settings(_show),
    ),
)
