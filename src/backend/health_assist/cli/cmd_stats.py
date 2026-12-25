"""``stats`` group: the derived wellbeing stats (health_assist/wellbeing/refresh.py).

``stats refresh`` runs the same function as the ``refresh_wellbeing`` job directly, as
``health_stats_writer``; ``stats status`` reads the derived tables as ``health_web_read``.
"""

from __future__ import annotations

import argparse
import json
from datetime import date

from .. import db, profile
from ..wellbeing import refresh as wellbeing_refresh
from ..wellbeing.common import REFRESH_METRICS
from .progress import add_quiet, reporter
from .registry import CliError, Command


def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}") from None
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")
    return parsed


def _subject(conn, requested: str | None) -> str:
    if requested is None:
        key = profile.default_subject(conn)
        if key is None:
            raise CliError("no default subject; is the schema applied? (health-assist db status)")
        return key
    if profile.subject(conn, requested) is None:
        raise CliError(f"no such subject {requested!r}")
    return requested


def _json_default(value):
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _refresh(args, settings) -> int:
    with db.connect(settings, "stats_writer", application="cli-stats") as conn:
        subject = _subject(conn, args.subject)
        conn.commit()
        progress = reporter(args.quiet)
        try:
            report = wellbeing_refresh.refresh(conn, subject, args.metric, args.start, args.end, progress)
        except wellbeing_refresh.RefreshError as exc:
            raise CliError(str(exc)) from None
    if args.json:
        print(json.dumps(report, default=_json_default, indent=2, sort_keys=True))
        return 0
    span = f"{report['start']}..{report['end']}" if report["start"] else "full history"
    print(f"subject {subject}: refreshed {args.metric} ({span})")
    print(f"{'METRIC':<15} {'METHOD':<14} {'RANGE':<23} {'BATCHES':>7} {'INPUTS':>8} {'WRITTEN':>8} {'DELETED':>8}")
    for name, item in report["metrics"].items():
        rng = f"{item['start']}..{item['end']}" if item["start"] else "(no data)"
        print(f"{name:<15} {item['method']:<14} {rng:<23} {item['batches']:>7} {item['inputs']:>8} "
              f"{item['rows_written']:>8} {item['rows_deleted']:>8}")
        if item["excluded"]:
            print("  excluded: " + ", ".join(f"{reason}={count}" for reason, count in item["excluded"].items()))
        if item["flags"]:
            print("  flags:    " + ", ".join(f"{flag}={count}" for flag, count in item["flags"].items()))
    return 0


def _status(args, settings) -> int:
    with db.connect(settings, "web_read", application="cli-stats") as conn:
        subject = _subject(conn, args.subject)
        report = wellbeing_refresh.status(conn, subject)
    if args.json:
        print(json.dumps(report, default=_json_default, indent=2, sort_keys=True))
        return 0
    print(f"subject {subject}")
    print(f"{'METRIC':<15} {'TABLE':<34} {'ROWS':>8} {'FIRST DAY':<11} {'LAST DAY':<11} {'METHODS':<16} LAST REFRESHED")
    for name, item in report["metrics"].items():
        for table in item["tables"]:
            methods = ",".join(table["methods"]) or "-"
            if table["methods"] and table["methods"] != [item["current_method"]]:
                methods += f" (current {item['current_method']})"
            refreshed = table["last_refreshed"].isoformat(timespec="seconds") if table["last_refreshed"] else "-"
            print(f"{name:<15} {table['table']:<34} {table['rows']:>8} {str(table['first_day'] or '-'):<11} "
                  f"{str(table['last_day'] or '-'):<11} {methods:<16} {refreshed}")
    return 0


def _refresh_arguments(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject key (default: the default subject)")
    parser.add_argument("--metric", choices=("all", *REFRESH_METRICS), default="all",
                        help="metric to rebuild (default: all)")
    parser.add_argument("--start", type=_date, metavar="YYYY-MM-DD",
                        help="first day (inclusive; with --end); without a range the full history is refreshed")
    parser.add_argument("--end", type=_date, metavar="YYYY-MM-DD", help="last day (inclusive; with --start)")
    add_quiet(parser, legacy_verbose=True)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")


def _status_arguments(parser):
    parser.add_argument("--subject", metavar="KEY", help="subject key (default: the default subject)")
    parser.add_argument("--json", action="store_true", help="print as JSON")


COMMANDS = (
    Command(
        group="stats", name="refresh",
        summary="Rebuild derived wellbeing stats (sleep, weight, BP, heart rate, SpO2, synced activity).",
        description="Runs the refresh_wellbeing handler directly: per metric it takes the metric's advisory lock, "
                    "walks the range (inclusive, or the subject's full history) in batches whose size adapts to the "
                    "input volume, and in one committed transaction per batch replaces every derived row of the "
                    "batch's days whatever its method version. Prints per metric the method, range, batches, inputs, "
                    "rows written and deleted, excluded inputs by reason and flag counts (e.g. offset_assumed, "
                    "tie_averaged, overlap_resolved). Metric activity rebuilds the Apple Health activity series; activity from a device export is primary data and stays as imported. "
                    "Progress goes to stderr, one timestamped line per step: a wait for a lock held by the worker "
                    "or another refresh, the range, each batch with the share done and the time so far, and a "
                    "summary per metric (names, days, counts and durations only); --quiet turns it off.",
        login="health_stats_writer", changes_data=True,
        examples=("health-assist stats refresh",
                  "health-assist stats refresh --subject default --metric sleep --start 2024-01-01 --end 2024-01-31"),
        arguments=_refresh_arguments, run=_refresh,
    ),
    Command(
        group="stats", name="status",
        summary="Show the derived wellbeing stats of a subject: rows, days, methods, last refresh.",
        description="Per metric and derived table: row count, first and last day, the method versions present "
                    "(and the current one when they differ) and the time of the last refresh. Read-only.",
        login="health_web_read", changes_data=False,
        examples=("health-assist stats status", "health-assist stats status --subject default --json"),
        arguments=_status_arguments, run=_status,
    ),
)
