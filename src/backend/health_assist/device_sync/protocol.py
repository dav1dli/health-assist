"""Puls Sync Protocol v1: body decoding and batch validation (no storage, no I/O).

The rules follow the protocol document of the PulsHealth project (docs/protocol/README.md
there): a gzipped NDJSON body, a header line with exact line counts, then sample lines (bare)
and wrapped lines (``deleted``, ``route``, ``series``, ``aggregate``, ``activitySummary``,
``profile``) in that order. Unknown fields are ignored; malformed input is a ``Refused`` with
status 400 (413 past the size limits). Nothing here logs or returns measured values.
"""

from __future__ import annotations

import json
import uuid
import zlib
from collections import Counter
from dataclasses import dataclass

DEFAULT_USER = "5ea4d000-0000-4000-8000-000000000001"
MAX_BODY = 64 << 20         # compressed request body (the proxy allows the same)
MAX_DECODED = 128 << 20     # decompressed NDJSON
MAX_COUNT, MAX_TOTAL = 100_000, 200_000
KINDS = {"quantity": None, "category": "category", "workout": "workout", "heartbeatSeries": "heartbeats",
         "ecg": "ecg", "stateOfMind": "stateOfMind", "medicationDose": "medicationDose"}
SLOTS = (("sampleCount", None), ("deletionCount", "deleted"), ("routeCount", "route"), ("seriesCount", "series"),
         ("aggregateCount", "aggregate"), ("activitySummaryCount", "activitySummary"), ("profileCount", "profile"))
WRAPPERS = frozenset(w for _, w in SLOTS if w)
REASONS = frozenset({"backfill", "incremental", "manual", "reconciliation"})
UNSUPPORTED = {"error": "unsupported protocol version", "supportedVersions": [1]}


class Refused(Exception):
    """A request the receiver answers with ``status`` and the JSON ``body``."""

    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error"))
        self.status, self.body = status, body


def bad(message: str) -> Refused:
    return Refused(400, {"error": message})


@dataclass(frozen=True)
class Batch:
    """A validated batch: header facts and per-type sample counts (no values)."""

    batch_id: str
    reason: str
    client_version: str | None
    line_counts: dict[str, int]
    type_counts: dict[str, int]

    @property
    def empty(self) -> bool:
        """A header-only batch, such as the app's connection probe."""
        return not any(self.line_counts.values())


def parse_uuid(value, what: str) -> str:
    """A canonical (lower-case) UUID string, or 400."""
    if isinstance(value, str) and len(value) == 36:
        try:
            return str(uuid.UUID(value))
        except ValueError:
            pass
    raise bad(f"{what}: malformed UUID")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_version(value) -> None:
    """``X-Puls-Protocol`` or ``schemaVersion``: absent (None) means 1; anything else must be 1."""
    if value is None:
        return
    if isinstance(value, str):
        if value.strip() != "1":
            raise Refused(400, UNSUPPORTED)
        return
    if isinstance(value, bool) or not isinstance(value, int) or value != 1:
        raise Refused(400, UNSUPPORTED)


def decode_body(raw: bytes, encoding: str | None) -> bytes:
    """The NDJSON of a ``gzip`` or ``identity`` body, capped at MAX_DECODED (413)."""
    encoding = (encoding or "identity").strip().lower()
    if encoding == "identity":
        if len(raw) > MAX_DECODED:
            raise Refused(413, {"error": "decoded body too large"})
        return raw
    if encoding != "gzip":
        raise bad(f"unsupported Content-Encoding {encoding!r}")
    inflater, out, size, data = zlib.decompressobj(16 + zlib.MAX_WBITS), [], 0, raw
    try:
        while data:
            chunk = inflater.decompress(data, 1 << 20)
            size += len(chunk)
            if size > MAX_DECODED:
                raise Refused(413, {"error": "decoded body too large"})
            out.append(chunk)
            data = inflater.unconsumed_tail
            if inflater.eof:
                break
    except zlib.error as exc:
        raise bad(f"bad gzip: {exc}") from None
    if not inflater.eof:
        raise bad("bad gzip: truncated")
    return b"".join(out)


def _check_sample(line: dict, n: int) -> None:
    where = f"sample {n}"
    if WRAPPERS & line.keys():
        raise bad(f"{where}: wrapper key in a sample slot")
    kind = line.get("kind")
    if kind not in KINDS:
        raise bad(f"{where}: invalid kind {str(kind)[:40]!r}")
    parse_uuid(line.get("uuid"), where)
    if not isinstance(line.get("type"), str) or not line["type"] or len(line["type"]) > 200:
        raise bad(f"{where}: missing type")
    if not _number(line.get("start")):
        raise bad(f"{where}: missing start")
    detail = KINDS[kind]
    if detail and line.get(detail) is None:
        raise bad(f"{where}: missing {detail} for kind {kind}")
    if kind == "category" and (isinstance(line["category"], bool) or not isinstance(line["category"], int)):
        raise bad(f"{where}: category must be an integer")


def parse_batch(data: bytes) -> Batch:
    """Validate the framing of a decoded body; 400 (or the fixed unsupported-version body)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise bad("body is not UTF-8") from None
    lines = (line for line in text.split("\n") if line.strip())
    try:
        header = json.loads(next(lines))
    except StopIteration:
        raise bad("empty batch") from None
    except ValueError:
        raise bad("header: bad JSON") from None
    if not isinstance(header, dict):
        raise bad("header: not an object")
    check_version(header.get("schemaVersion"))
    batch_id = parse_uuid(header.get("batchID"), "header batchID")
    for name in ("deviceID", "type"):
        if not isinstance(header.get(name), str) or not header[name]:
            raise bad(f"header: missing {name}")
    if header.get("reason") not in REASONS:
        raise bad("header: bad reason")
    if not _number(header.get("exportedAt")):
        raise bad("header: missing exportedAt")
    counts: dict[str, int] = {}
    for name, _ in SLOTS:
        value = header.get(name) or 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise bad(f"header: bad {name}")
        if value > MAX_COUNT:
            raise Refused(413, {"error": f"header: {name} over {MAX_COUNT}"})
        counts[name] = value
    if counts["profileCount"] > 1:
        raise bad("header: profileCount over 1")
    if sum(counts.values()) > MAX_TOTAL:
        raise Refused(413, {"error": f"header: counts over {MAX_TOTAL}"})

    types: Counter = Counter()
    n = 0
    for name, wrapper in SLOTS:
        for _ in range(counts[name]):
            n += 1
            try:
                line = json.loads(next(lines))
            except StopIteration:
                raise bad(f"line {n}: fewer lines than the header declares") from None
            except ValueError:
                raise bad(f"line {n}: bad JSON") from None
            if not isinstance(line, dict):
                raise bad(f"line {n}: not an object")
            if wrapper is None:
                if len(line) == 1 and "kind" not in line and isinstance(next(iter(line.values())), dict):
                    raise bad(f"line {n}: unknown or misplaced wrapper {str(next(iter(line)))[:40]!r}")
                _check_sample(line, n)
                types[line["type"]] += 1
            else:
                if set(line) != {wrapper} or not isinstance(line[wrapper], dict):
                    raise bad(f"line {n}: expected a {wrapper} line")
                if wrapper == "deleted":
                    parse_uuid(line["deleted"].get("uuid"), f"line {n} deletion")
                    if not isinstance(line["deleted"].get("type"), str):
                        raise bad(f"line {n}: deletion without type")
    if next(lines, None) is not None:
        raise bad("more lines than the header declares")
    client = header.get("clientVersion")
    return Batch(batch_id=batch_id, reason=header["reason"],
                 client_version=client[:100] if isinstance(client, str) and client else None,
                 line_counts=counts, type_counts=dict(types))


def without_routes(data: bytes, batch: Batch) -> tuple[bytes, Batch]:
    """A validated body without its workout GPS routes: the ``route`` lines are dropped and the
    header's ``routeCount`` becomes 0; every other line stays byte for byte. Locations are never
    stored (docs/components/device-ingest.md)."""
    routes = batch.line_counts["routeCount"]
    if not routes:
        return data, batch
    lines = [line for line in data.decode("utf-8").split("\n") if line.strip()]
    first = 1 + batch.line_counts["sampleCount"] + batch.line_counts["deletionCount"]  # the order of SLOTS
    header = {**json.loads(lines[0]), "routeCount": 0}
    kept = [json.dumps(header, separators=(",", ":")), *lines[1:first], *lines[first + routes:]]
    stripped = ("\n".join(kept) + "\n").encode("utf-8")
    return stripped, parse_batch(stripped)
