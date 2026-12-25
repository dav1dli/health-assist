"""Import batches archived as files by the proof-of-concept receiver (poc/pulshealth).

Layout: ``<dir>/<user-id>/<batch-id>.ndjson.gz`` with ``<batch-id>.meta.json`` (receivedAt,
reason, wakeTrigger, clientVersion). Every batch is validated like an upload (GPS routes are
discarded too) and stored for one
connection, keeping its receive time; a batch ID already stored for the connection is skipped.
Runs as ``health_migrator`` in one transaction.
"""

from __future__ import annotations

import datetime
import gzip
import hashlib
import json
from pathlib import Path

import psycopg

from . import protocol


class ArchiveError(Exception):
    pass


def batches_in(directory: Path) -> list[tuple[Path, dict]]:
    """(body path, meta) of every archived batch of one user directory, oldest first."""
    found = []
    for meta_path in sorted(directory.glob("*.meta.json")):
        body = meta_path.with_name(meta_path.name[: -len(".meta.json")] + ".ndjson.gz")
        if body.is_file():
            found.append((body, json.loads(meta_path.read_text(encoding="utf-8"))))
    found.sort(key=lambda item: float(item[1].get("receivedAt") or 0))
    return found


def import_archive(conn: psycopg.Connection, directory: Path, connection_id: int) -> dict:
    """Store the batches of ``directory`` (one user's archive) for ``connection_id``;
    returns counts. Raises ArchiveError for an unknown connection or an invalid file."""
    row = conn.execute("SELECT subject_key FROM device_sync.connections WHERE id = %s", (connection_id,)).fetchone()
    if row is None:
        raise ArchiveError(f"no connection {connection_id}")
    stored = skipped = empty = 0
    for body_path, meta in batches_in(directory):
        raw = body_path.read_bytes()
        try:
            decoded = protocol.decode_body(raw, "gzip")
            decoded, batch = protocol.without_routes(decoded, protocol.parse_batch(decoded))
        except protocol.Refused as exc:
            raise ArchiveError(f"{body_path.name}: {exc.body.get('error')}") from None
        if batch.empty:
            empty += 1
            continue
        received = datetime.datetime.fromtimestamp(float(meta["receivedAt"]), tz=datetime.timezone.utc)
        trigger = (meta.get("wakeTrigger") or "")[:40] or None
        cur = conn.execute(
            "INSERT INTO device_sync.batches (connection_id, subject_key, batch_id, received_at, reason, wake_trigger, "
            "client_version, line_counts, type_counts, body_gzip, body_sha256, body_bytes) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (connection_id, batch_id) DO NOTHING",
            (connection_id, row["subject_key"], batch.batch_id, received, batch.reason, trigger, batch.client_version,
             json.dumps(batch.line_counts), json.dumps(batch.type_counts), gzip.compress(decoded, 6),
             hashlib.sha256(decoded).hexdigest(), len(decoded)))
        if cur.rowcount:
            stored += 1
        else:
            skipped += 1
    return {"stored": stored, "already_stored": skipped, "probes_skipped": empty}
