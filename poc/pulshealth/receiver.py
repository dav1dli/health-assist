#!/usr/bin/env python3
"""Proof-of-concept receiver for the Puls Sync Protocol v1 (PulsHealth iOS app).

Accepts uploads, validates their framing and archives every batch verbatim (gzipped NDJSON)
so the real importer can replay it later: the app treats any 2xx as stored for good and never
sends that data again. Nothing goes to the database. Spec: docs/spec/apple-health-sync.md.

    receiver.py --token-file FILE --archive-dir DIR [--listen 127.0.0.1] [--port 8450]

Endpoints: POST /v1/batches, GET /v1/capabilities (bearer), GET /healthz (open).
Archive layout: DIR/<user-id>/<batch-id>.ndjson.gz plus <batch-id>.meta.json; a replayed
batch ID is a no-op. Logs counts per type, never values. Standard library only.
"""
from __future__ import annotations

import argparse
import gzip
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import uuid
import zlib
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_USER = "5ea4d000-0000-4000-8000-000000000001"
MAX_BODY = 256 << 20          # compressed request body
MAX_DECODED = 128 << 20       # decompressed NDJSON
MAX_COUNT, MAX_TOTAL = 100_000, 200_000
KINDS = {"quantity": None, "category": "category", "workout": "workout", "heartbeatSeries": "heartbeats",
         "ecg": "ecg", "stateOfMind": "stateOfMind", "medicationDose": "medicationDose"}
SLOTS = [("sampleCount", None), ("deletionCount", "deleted"), ("routeCount", "route"),
         ("seriesCount", "series"), ("aggregateCount", "aggregate"),
         ("activitySummaryCount", "activitySummary"), ("profileCount", "profile")]
WRAPPERS = {w for _, w in SLOTS if w}
REASONS = {"backfill", "incremental", "manual", "reconciliation"}
UNSUPPORTED = {"error": "unsupported protocol version", "supportedVersions": [1]}


class Refused(Exception):
    def __init__(self, status: int, body: dict):
        super().__init__(body.get("error"))
        self.status, self.body = status, body


def bad(message: str) -> Refused:
    return Refused(400, {"error": message})


def parse_uuid(value, what: str) -> str:
    if isinstance(value, str) and len(value) == 36:
        try:
            return str(uuid.UUID(value))
        except ValueError:
            pass
    raise bad(f"{what}: malformed UUID")


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def check_version(value) -> None:
    """Absent or null means 1; anything else must be the integer 1."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value != 1:
        raise Refused(400, UNSUPPORTED)


def decode_body(raw: bytes, encoding: str) -> bytes:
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
    except zlib.error as e:
        raise bad(f"bad gzip: {e}")
    if not inflater.eof:
        raise bad("bad gzip: truncated")
    return b"".join(out)


def check_sample(line: dict, n: int) -> None:
    where = f"sample {n}"
    if WRAPPERS & line.keys():
        raise bad(f"{where}: wrapper key in a sample slot")
    kind = line.get("kind")
    if kind not in KINDS:
        raise bad(f"{where}: invalid kind {kind!r}")
    parse_uuid(line.get("uuid"), where)
    if not isinstance(line.get("type"), str) or not line["type"]:
        raise bad(f"{where}: missing type")
    if not is_number(line.get("start")):
        raise bad(f"{where}: missing start")
    detail = KINDS[kind]
    if detail and line.get(detail) is None:
        raise bad(f"{where}: missing {detail} for kind {kind}")
    if kind == "category" and (isinstance(line["category"], bool) or not isinstance(line["category"], int)):
        raise bad(f"{where}: category must be an integer")


def parse_batch(text: str) -> tuple[dict, list[dict]]:
    """Validate framing; returns the header and the sample lines (for the log)."""
    lines = (l for l in text.split("\n") if l.strip())
    try:
        header = json.loads(next(lines))
    except StopIteration:
        raise bad("empty batch")
    except ValueError:
        raise bad("header: bad JSON")
    if not isinstance(header, dict):
        raise bad("header: not an object")
    check_version(header.get("schemaVersion"))
    parse_uuid(header.get("batchID"), "header batchID")
    for field in ("deviceID", "type"):
        if not isinstance(header.get(field), str) or not header[field]:
            raise bad(f"header: missing {field}")
    if header.get("reason") not in REASONS:
        raise bad(f"header: bad reason {header.get('reason')!r}")
    if not is_number(header.get("exportedAt")):
        raise bad("header: missing exportedAt")
    counts = {}
    for field, _ in SLOTS:
        value = header.get(field, 0)
        if value is None:
            value = 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise bad(f"header: bad {field}")
        if value > MAX_COUNT:
            raise Refused(413, {"error": f"header: {field} over {MAX_COUNT}"})
        counts[field] = value
    if counts["profileCount"] > 1:
        raise bad("header: profileCount over 1")
    if sum(counts.values()) > MAX_TOTAL:
        raise Refused(413, {"error": f"header: counts over {MAX_TOTAL}"})

    samples, n = [], 0
    for field, wrapper in SLOTS:
        for _ in range(counts[field]):
            n += 1
            try:
                line = json.loads(next(lines))
            except StopIteration:
                raise bad(f"line {n}: fewer lines than the header declares")
            except ValueError:
                raise bad(f"line {n}: bad JSON")
            if not isinstance(line, dict):
                raise bad(f"line {n}: not an object")
            if wrapper is None:
                if len(line) == 1 and isinstance(next(iter(line.values())), dict) and "kind" not in line:
                    raise bad(f"line {n}: unknown or misplaced wrapper {next(iter(line))!r}")
                check_sample(line, n)
                samples.append(line)
            else:
                if set(line) != {wrapper} or not isinstance(line[wrapper], dict):
                    raise bad(f"line {n}: expected a {wrapper} line")
                if wrapper == "deleted":
                    parse_uuid(line["deleted"].get("uuid"), f"line {n} deletion")
                    if not isinstance(line["deleted"].get("type"), str):
                        raise bad(f"line {n}: deletion without type")
    if next(lines, None) is not None:
        raise bad("more lines than the header declares")
    return header, samples


class Archive:
    def __init__(self, root: str):
        self.root = root
        self.lock = threading.Lock()
        os.makedirs(root, mode=0o700, exist_ok=True)

    @staticmethod
    def _write(path: str, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def store(self, user: str, header: dict, decoded: bytes, meta: dict) -> bool:
        """Returns False when the batch ID was already stored for this user (replay)."""
        directory = os.path.join(self.root, user)
        batch = str(uuid.UUID(header["batchID"]))
        data_path = os.path.join(directory, batch + ".ndjson.gz")
        with self.lock:
            if os.path.exists(data_path):
                return False
            os.makedirs(directory, mode=0o700, exist_ok=True)
            self._write(os.path.join(directory, batch + ".meta.json"),
                        json.dumps(meta, sort_keys=True).encode())
            self._write(data_path, gzip.compress(decoded, 6))
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        return True


def make_handler(token: bytes, archive: Archive, bound_user: str | None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "health-assist-pulshealth-poc"
        sys_version = ""

        def log_message(self, fmt, *args):  # access log without query strings or headers
            sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}\n")

        def reply(self, status: int, body: dict | None = None) -> None:
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authorized(self) -> bool:
            value = self.headers.get("Authorization", "")
            given = value[7:].strip().encode() if value[:7].lower() == "bearer " else b""
            return hmac.compare_digest(given, token)

        def user(self) -> str:
            value = self.headers.get("X-User-ID")
            user = DEFAULT_USER if value is None else parse_uuid(value.strip(), "X-User-ID")
            if bound_user and user != bound_user:
                raise Refused(403, {"error": "X-User-ID does not match this token"})
            return user

        def read_body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.close_connection = True
                raise Refused(411, {"error": "Content-Length required"})
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                raise Refused(413, {"error": "body too large"})
            return self.rfile.read(length)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/healthz":
                return self.reply(200, {"ok": True})
            if path == "/v1/capabilities":
                if not self.authorized():
                    return self.reply(401, {"error": "unauthorized"})
                try:
                    self.user()
                except Refused as e:
                    return self.reply(e.status, e.body)
                return self.reply(200, {"protocolVersions": [1], "features": ["batches"],
                                        "server": "health-assist-pulshealth-poc", "version": "0"})
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path.split("?")[0] != "/v1/batches":
                self.close_connection = True
                return self.reply(404, {"error": "not found"})
            try:
                raw = self.read_body()  # always drain, so a refusal keeps the connection usable
                version = self.headers.get("X-Puls-Protocol")
                if version is not None and version.strip() != "1":
                    raise Refused(400, UNSUPPORTED)
                if not self.authorized():
                    raise Refused(401, {"error": "unauthorized"})
                user = self.user()
                wake = self.headers.get("X-Wake-ID")
                if wake is not None:
                    parse_uuid(wake.strip(), "X-Wake-ID")
                decoded = decode_body(raw, self.headers.get("Content-Encoding"))
                try:
                    text = decoded.decode("utf-8")
                except UnicodeDecodeError:
                    raise bad("body is not UTF-8")
                header, samples = parse_batch(text)
                meta = {
                    "receivedAt": time.time(), "user": user, "batchID": header["batchID"],
                    "reason": header["reason"], "clientVersion": header.get("clientVersion"),
                    "wakeTrigger": self.headers.get("X-Wake-Trigger"), "wakeID": wake,
                    "counts": {f: header.get(f, 0) or 0 for f, _ in SLOTS},
                }
                try:
                    stored = archive.store(user, header, decoded, meta)
                except OSError as e:
                    raise Refused(503, {"error": f"archive unavailable: {e.strerror}"})
            except Refused as e:
                self.log_batch_refusal(e)
                return self.reply(e.status, e.body)
            types = Counter(s["type"].removeprefix("HKQuantityTypeIdentifier").removeprefix("HKCategoryTypeIdentifier")
                            for s in samples)
            counts = " ".join(f"{k}={v}" for k, v in meta["counts"].items() if v)
            sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} batch user={user[:8]} reason={meta['reason']} "
                             f"wake={meta['wakeTrigger'] or '-'} {'stored' if stored else 'replay'} "
                             f"{counts or 'probe'} {dict(types) if types else ''}\n")
            self.reply(200)

        def log_batch_refusal(self, e: Refused) -> None:
            sys.stderr.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} refused {e.status} {e.body.get('error')}\n")

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--token-file", required=True, help="file holding the bearer token")
    ap.add_argument("--archive-dir", required=True, help="where batches are kept (outside the repository)")
    ap.add_argument("--listen", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8450)
    ap.add_argument("--user-id", help="bind the token to this X-User-ID (others get 403)")
    args = ap.parse_args()
    with open(args.token_file, "rb") as f:
        token = f.read().strip()
    if len(token) < 16:
        sys.exit("token file must hold at least 16 characters")
    bound = parse_uuid(args.user_id, "--user-id") if args.user_id else None
    server = ThreadingHTTPServer((args.listen, args.port), make_handler(token, Archive(args.archive_dir), bound))
    sys.stderr.write(f"listening on {args.listen}:{args.port}, archive {args.archive_dir}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
