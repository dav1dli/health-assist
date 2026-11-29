"""``intake`` group: read-only view of the intake queue (health_assist/intake/view.py).

Decisions are not available until intake is rebuilt. Uses ``health_web_read``.
"""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import date

from .. import db, intake
from .cmd_documents import resolve_subject
from .registry import CliError, Command


def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.isoformat() != value:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")
    return parsed


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an upload id (UUID): {value!r}") from None


def _bounded(low: int, high: int):
    def parse(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError:
            parsed = low - 1
        if not low <= parsed <= high:
            raise argparse.ArgumentTypeError(f"must be {low}-{high}: {value!r}")
        return parsed
    return parse


def _intake_error(exc: intake.IntakeError) -> CliError:
    return CliError({
        "document_not_found": "no such upload for this subject",
        "document_deleted": "the upload was removed from the active library",
        "integrity_failed": "the stored original failed its integrity check (SHA-256 mismatch)",
    }[exc.code])


def _list(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-intake") as conn:
        subject = resolve_subject(conn, args.subject)
        try:
            page = intake.queue(conn, subject, args.start, args.end, args.query, args.kind, args.limit, args.offset)
        except ValueError as exc:
            raise CliError(str(exc)) from None
    print(f"{'UPLOAD':<36} {'STATUS':<17} {'DATE':<10} {'KIND':<16} {'REV':>3} FILENAME")
    for row in page["items"]:
        print(f"{row['document_id']:<36} {row['status']:<17} {row['display_date'].isoformat():<10} "
              f"{row['kind'] or '-':<16} {row['revision'] or '-':>3} {row['filename']}")
    return 0


def _show(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-intake") as conn:
        subject = resolve_subject(conn, args.subject)
        try:
            detail = intake.detail(conn, subject, args.upload_id)
        except intake.IntakeError as exc:
            raise _intake_error(exc) from None
    if args.json:
        print(json.dumps(detail, indent=2, sort_keys=True, default=str))
        return 0
    print(f"upload:        {detail['document_id']}")
    if detail.get("status"):  # received, page text not extracted (yet)
        print(f"filename:      {detail['filename']} ({detail['media_type']}, {detail['bytes']} bytes)")
        print(f"sha256:        {detail['source_sha256']}")
        print(f"status:        {detail['status']}"
              + (f" ({detail['failure_code']})" if detail.get("failure_code") else ""))
        return 0
    print(f"filename:      {detail['filename']} ({detail['media_type']}, {detail['bytes']} bytes, "
          f"{detail['page_count']} page(s))")
    print(f"sha256:        {detail['source_sha256']} (original verified)")
    print(f"received:      {detail['received_at'].isoformat(timespec='seconds')}")
    print(f"extraction:    {detail['extraction_method']}")
    proposal = detail["proposal"]
    if proposal is None:
        print("proposal:      none (awaiting draft)")
    else:
        payload = proposal["payload"] if isinstance(proposal["payload"], dict) else {}
        counts = ", ".join(f"{len(payload.get(k) or [])} {k}" for k in ("laboratories", "medications", "clarifications"))
        print(f"proposal:      revision {proposal['revision']}, sha256 {proposal['sha256']} "
              f"({'hash verified' if proposal.get('hash_verified') else 'hash NOT verified'}; "
              f"{payload.get('document_type', '-')}; {counts})")
    accepted = detail["accepted"]
    print(f"accepted:      {'revision ' + str(accepted['revision']) if accepted else 'no'}")
    print("decisions:")
    for decision in detail["decisions"] or []:
        print(f"  {decision['decided_at'].isoformat(timespec='seconds')}  revision {decision['revision']} "
              f"{decision['decision']} by {decision['reviewer']}")
    if not detail["decisions"]:
        print("  none")
    return 0


def _subject_option(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject (default: the default subject)")


def _list_arguments(parser):
    _subject_option(parser)
    parser.add_argument("--start", type=_date, metavar="YYYY-MM-DD", help="earliest document date")
    parser.add_argument("--end", type=_date, metavar="YYYY-MM-DD", help="latest document date")
    parser.add_argument("--query", default="", help="text to find in filename or title (max 200 characters)")
    parser.add_argument("--kind", choices=intake.DOCUMENT_TYPES, help="document type")
    parser.add_argument("--limit", type=_bounded(1, intake.QUEUE_PAGE_MAX), default=intake.QUEUE_PAGE_DEFAULT,
                        help="page size (1-100)")
    parser.add_argument("--offset", type=_bounded(0, intake.QUEUE_OFFSET_MAX), default=0, help="rows to skip")


def _show_arguments(parser):
    parser.add_argument("upload_id", type=_uuid, help="upload id (UUID, from `intake list`)")
    _subject_option(parser)
    parser.add_argument("--json", action="store_true", help="print the full detail, including the proposal payload")


COMMANDS = (
    Command(
        group="intake", name="list",
        summary="List uploads waiting for a draft or a decision (read-only).",
        description="Prints the approval queue of one subject: uploads awaiting a draft, pending, or needing "
                    "review; accepted, rejected and deleted uploads are not listed. Decisions are not available "
                    "until intake is rebuilt.",
        login="health_web_read", changes_data=False,
        examples=("health-assist intake list", "health-assist intake list --kind laboratory --start 2024-01-01"),
        arguments=_list_arguments, run=_list,
    ),
    Command(
        group="intake", name="show",
        summary="Show one upload with its latest proposal and decisions (read-only).",
        description="Verifies the stored original against its SHA-256 (exit 1 on mismatch) and prints its "
                    "metadata, the latest proposal's revision and hash with item counts, and the decisions. "
                    "--json prints everything, including the proposal payload.",
        login="health_web_read", changes_data=False,
        examples=("health-assist intake show 3f1c2a9e-5b7d-4e1f-8a2b-0c9d8e7f6a5b",),
        arguments=_show_arguments, run=_show,
    ),
)
