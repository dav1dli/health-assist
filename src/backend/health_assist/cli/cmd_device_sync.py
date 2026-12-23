"""``device-sync`` commands: the device ingest service and the import of archived batches."""

from __future__ import annotations

import argparse
from pathlib import Path

from .. import db
from .registry import CliError, Command, no_arguments


def _serve(args, settings) -> int:
    import uvicorn

    from ..device_sync.ingest import create_app

    app = create_app(settings)
    uvicorn.run(app, host=settings.device_ingest_bind_host, port=settings.device_ingest_bind_port, workers=1,
                proxy_headers=False, server_header=False, access_log=False, log_level=settings.log_level.lower(),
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


COMMANDS = (
    Command(
        group="device-sync", name="serve",
        summary="Run the device ingest service for PulsHealth uploads (token-authenticated).",
        description="Listens on HEALTH_DEVICE_INGEST_BIND_HOST:HEALTH_DEVICE_INGEST_BIND_PORT and accepts the Puls "
                    "Sync Protocol v1: POST /v1/batches, GET /v1/capabilities and GET /healthz. Each phone sends "
                    "the bearer token and X-User-ID of its connection (made in Admin › Device sync); the token is "
                    "checked by its SHA-256. Valid batches are stored verbatim in device_sync.batches and "
                    "committed before the answer; they are not yet imported into observations. It runs as "
                    "health_device_ingest, which can only authenticate connections and store batches. One worker, "
                    "no proxy headers, no access log; logs never contain values.",
        login="health_device_ingest", changes_data=True,
        examples=("health-assist device-sync serve",),
        arguments=no_arguments, run=_serve,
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
