"""``documents`` group: filed-document deletion (health_assist/deletion.py). The read
commands of the group (``search``, ``show``) live in cmd_clinical.py.

The plan reads with ``health_web_read``; the deletion runs through
``health.delete_filed_document()`` as ``health_web_write`` with the actor
``local:<os user>``.
"""

from __future__ import annotations

import argparse

from .. import db, deletion, profile
from .actor import local_actor
from .registry import CliError, Command


def _document_id(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        parsed = 0
    if not 1 <= parsed <= 9223372036854775807:
        raise argparse.ArgumentTypeError(f"not a filed document id: {value!r}")
    return parsed


def resolve_subject(conn, requested: str | None) -> str:
    """The requested subject (must exist) or the default subject."""
    if requested is None:
        key = profile.default_subject(conn)
        if key is None:
            raise CliError("no default subject; is the schema applied? (health-assist db status)")
        return key
    if profile.subject(conn, requested) is None:
        raise CliError(f"unknown subject {requested!r} (see health-assist subjects list)")
    return requested


def _deletion_error(exc: deletion.DeletionError) -> CliError:
    if isinstance(exc, deletion.DocumentProtected):
        detail = deletion.PROTECTED_REASONS.get(exc.reason or "", "the database refused the deletion")
        return CliError(f"protected: {detail}")
    return CliError({
        "document_not_found": "no such active filed document for this subject",
        "filename_mismatch": "the --filename does not match the original filename exactly; nothing was deleted",
        "invalid_deletion_request": "a --reason of 5 to 500 characters is required",
        "deletion_conflict": "the document changed while deleting; review the plan again",
    }[exc.code])


def print_plan(plan: dict) -> None:
    for label, key in (("document", "document_id"), ("subject", "subject"), ("filename", "filename"),
                       ("source sha256", "source_sha256"), ("upload", "upload_id"), ("revision", "revision"),
                       ("proposal sha256", "proposal_sha256"), ("accepted", "accepted"),
                       ("affected mapped results", "affected_mapped_results")):
        value = plan[key]
        print(f"{label + ':':<25}{'-' if value is None else value}")
    if plan["can_delete"]:
        print(f"{'can delete:':<25}yes ({plan['deletion_mode']})")
    else:
        print(f"{'can delete:':<25}no: {plan['protected_message']}")


def _plan(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-documents") as conn:
        subject = resolve_subject(conn, args.subject)
        try:
            plan = deletion.plan(conn, subject, args.document_id)
        except deletion.DeletionError as exc:
            raise _deletion_error(exc) from None
    print_plan(plan)
    return 0


def _delete(args, settings) -> int:
    if not args.yes:
        raise CliError("deletion has no undo; add --yes to confirm")
    with db.connect(settings, "web_read", application="cli-documents") as read_conn, \
            db.connect(settings, "web_write", application="cli-documents") as write_conn:
        subject = resolve_subject(read_conn, args.subject)
        try:
            plan = deletion.plan(read_conn, subject, args.document_id)
            read_conn.rollback()
            snapshot = deletion.Snapshot(plan["source_sha256"], plan["revision"], plan["proposal_sha256"],
                                         plan["accepted"])
            result = deletion.delete(read_conn, write_conn, subject, args.document_id, snapshot, args.filename,
                                     args.reason, local_actor())
        except deletion.DeletionError as exc:
            raise _deletion_error(exc) from None
    print(f"deleted document {result['document_id']} ({result['deletion_mode']})")
    return 0


def _subject_option(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject the document belongs to (default: the default "
                                                         "subject)")


def _plan_arguments(parser):
    parser.add_argument("document_id", type=_document_id, help="filed document id (health.documents.id)")
    _subject_option(parser)


def _delete_arguments(parser):
    _plan_arguments(parser)
    parser.add_argument("--filename", required=True, help="the original filename, typed exactly (as in the plan)")
    parser.add_argument("--reason", required=True, help="why the document is removed (5-500 characters; audited)")
    parser.add_argument("--yes", action="store_true", help="confirm: there is no undelete")


COMMANDS = (
    Command(
        group="documents", name="deletion-plan",
        summary="Show whether a filed document can be deleted, and what it affects.",
        description="Prints the source hash, latest proposal revision and hash, accepted flag, how many active "
                    "assay mappings use its lab results, and whether it can be deleted. Only documents filed from "
                    "an intake upload (clinical, reviewed, under intake/, without source records) can be "
                    "deleted; bundle-imported documents are protected.",
        login="health_web_read", changes_data=False,
        examples=("health-assist documents deletion-plan 42", "health-assist documents deletion-plan 42 --subject alex"),
        arguments=_plan_arguments, run=_plan,
    ),
    Command(
        group="documents", name="delete",
        summary="Remove a filed intake document from the active library (audited, no undo).",
        description="Reads the plan, requires --filename to equal the stored original filename and --yes, then "
                    "calls health.delete_filed_document() with the plan's snapshot. A receipt with the actor "
                    "local:<operating-system user> and the reason is written to health.document_deletions; the "
                    "original bytes and history are retained but hidden from every read.",
        login="health_web_read, health_web_write", changes_data=True,
        examples=("health-assist documents delete 42 --filename report.pdf --reason 'uploaded twice' --yes",),
        arguments=_delete_arguments, run=_delete,
    ),
)
