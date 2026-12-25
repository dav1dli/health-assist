"""``device-sync`` commands: the ingest service, the import into wellbeing data, archived batches."""

from __future__ import annotations

import argparse
from pathlib import Path

from .. import db
from .progress import add_quiet, reporter
from .registry import CliError, Command, no_arguments


def _serve(args, settings) -> int:
    import uvicorn

    from ..device_sync.ingest import create_app

    app = create_app(settings)
    uvicorn.run(app, host=settings.device_ingest_bind_host, port=settings.device_ingest_bind_port, workers=1,
                proxy_headers=False, server_header=False, access_log=False, log_config=None,
                log_level=settings.log_level.lower(),
                timeout_keep_alive=30)
    return 0


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _import_arguments(parser):
    parser.add_argument("--dir", type=Path, required=True,
                        help="one user's archive directory (<archive>/<user-id>) with *.ndjson.gz and *.meta.json")
    parser.add_argument("--connection", type=_positive_int, required=True,
                        help="connection id (Admin › Device sync) the batches belong to")


def _import(args, settings) -> int:
    from ..device_sync.archive import ArchiveError, import_archive

    if not args.dir.is_dir():
        raise CliError(f"{args.dir} is not a directory")
    with db.connect(settings, "migrator") as conn:
        try:
            result = import_archive(conn, args.dir, args.connection)
        except ArchiveError as exc:
            conn.rollback()
            raise CliError(str(exc)) from None
        conn.commit()
    print(f"stored {result['stored']}, already stored {result['already_stored']}, "
          f"probes skipped {result['probes_skipped']}")
    return 0


def _limit_arguments(parser):
    parser.add_argument("--retry-failed", action="store_true",
                        help="also try the batches recorded as failed again (e.g. after an update)")
    parser.add_argument("--limit", type=_positive_int, default=1000,
                        help="at most this many batches in this run (default 1000)")
    add_quiet(parser)


def _run_import(args, settings) -> int:
    from ..device_sync import importer
    from ..jobs import worker_actor

    with db.connect(settings, "stats_writer", application="device-sync-import") as conn:
        if not importer.available(conn):
            raise CliError("the schema has no device sync import yet: run db migrate")
        conn.rollback()
        if args.retry_failed:
            print(f"failed batches to try again: {importer.retry_failed(conn)}")
        report = importer.run(conn, worker_actor().replace("worker:", "cli:", 1), limit=args.limit,
                              progress=reporter(args.quiet))
    print(f"batches imported {report['batches']}, failed {report['failed']}, records {report['records']}, "
          f"observations {report['observations']}, repeated {report['repeated']}, "
          f"superseded {report['superseded']}, deleted {report['deleted']}")
    for subject, rebuilt in report["rebuilt"].items():
        for name, result in rebuilt.items():
            print(f"rebuilt {subject} {name} {result['start']}..{result['end']}")
    if report["rebuild_failed"]:
        raise CliError("not rebuilt (the days stay marked, run the command again): "
                       + ", ".join(report["rebuild_failed"]))
    return 0


COMMANDS = (
    Command(
        group="device-sync", name="serve",
        summary="Run the device ingest service for PulsHealth uploads (token-authenticated).",
        description="Listens on HEALTH_DEVICE_INGEST_BIND_HOST:HEALTH_DEVICE_INGEST_BIND_PORT and accepts the Puls "
                    "Sync Protocol v1: POST /v1/batches, GET /v1/capabilities and GET /healthz. Each phone sends "
                    "the bearer token and X-User-ID of its connection (made in Admin › Device sync); the token is "
                    "checked by its SHA-256. Valid batches are stored verbatim in device_sync.batches and "
                    "committed before the answer; the job worker imports them into wellbeing data. It runs as "
                    "health_device_ingest, which can only authenticate connections and store batches. One worker, "
                    "no proxy headers, no access log; logs never contain values.",
        login="health_device_ingest", changes_data=True,
        examples=("health-assist device-sync serve",),
        arguments=no_arguments, run=_serve,
    ),
    Command(
        group="device-sync", name="import",
        summary="Import stored device sync batches into wellbeing data now (the worker does it when idle).",
        description="Imports every stored PulsHealth batch not yet imported, oldest first: samples become source "
                    "records and wellbeing observations (ingest apple_health_sync), newer Apple Health versions "
                    "of a measurement and deletions mark older observations as not preferred, then the changed "
                    "days are rebuilt (sleep, weight, heart rate, SpO2, blood pressure refresh and the Apple "
                    "Health activity series). Days left over from an interrupted run are rebuilt too. A batch "
                    "that cannot be read or stored is recorded as failed and skipped; --retry-failed tries "
                    "those again. "
                    "Safe to run while the worker runs (shared locks). Progress goes to stderr, one timestamped "
                    "line per batch and rebuild step (batch ids, counts, days; never values); --quiet turns it off.",
        login="health_stats_writer", changes_data=True,
        examples=("health-assist device-sync import", "health-assist device-sync import --retry-failed"),
        arguments=_limit_arguments, run=_run_import,
    ),
    Command(
        group="device-sync", name="import-archive",
        summary="Store batches the proof-of-concept receiver archived as files for one connection.",
        description="Reads <dir>/*.ndjson.gz with their *.meta.json (the layout of poc/pulshealth/receiver.py), "
                    "validates each batch like an upload and stores it in device_sync.batches for the given "
                    "connection with its original receive time. Batch IDs already stored for the connection are "
                    "skipped, header-only probes are not stored. One transaction: an invalid file stores nothing.",
        login="health_migrator", changes_data=True,
        examples=("health-assist device-sync import-archive --dir /archive/<user-id> --connection 1",),
        arguments=_import_arguments, run=_import,
    ),
)
