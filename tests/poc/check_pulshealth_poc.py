"""Checks poc/pulshealth/receiver.py and summarize.py with synthetic batches (no real data).

Run by tests/poc/run_pulshealth_poc_test.sh inside a throwaway container.
"""
from __future__ import annotations

import gzip
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
POC = os.path.join(ROOT, "poc", "pulshealth")
USER = "0b0e0a0d-0000-4000-8000-00000000c0de"
TOKEN = "synthetic-test-token-0123456789"
failures: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("ok   " if cond else "FAIL ") + what)
    if not cond:
        failures.append(what)


def header(batch: str, samples: int = 0, deletions: int = 0, reason: str = "incremental", **extra) -> dict:
    return {"schemaVersion": 1, "clientVersion": "test", "batchID": batch, "deviceID": "test-device",
            "type": "HKQuantityTypeIdentifierHeartRate", "reason": reason, "exportedAt": 1765000000000.5,
            "sampleCount": samples, "deletionCount": deletions, **extra}


def sample(uid: str, type_id: str, start: float, kind: str = "quantity", **fields) -> dict:
    base = {"uuid": uid, "type": type_id, "kind": kind, "start": start, "end": start + 60000,
            "sourceName": "Example Watch App", "sourceBundleID": "com.example.watch", "device": "Example Watch",
            "startContext": {"timeZoneID": "Europe/Berlin", "utcOffsetSeconds": 3600, "source": "device_current"}}
    base.update(fields)
    return base


def post(port: int, lines: list[dict], token: str = TOKEN, headers: dict | None = None) -> int:
    body = gzip.compress("".join(json.dumps(l) + "\n" for l in lines).encode())
    h = {"Authorization": f"Bearer {token}", "X-Puls-Protocol": "1", "X-User-ID": USER,
         "Content-Type": "application/x-ndjson", "Content-Encoding": "gzip", "X-Wake-Trigger": "observer"}
    h.update(headers or {})
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/batches", data=body, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def main() -> None:
    work = tempfile.mkdtemp(prefix="ha-poc-")
    archive, token_file = os.path.join(work, "archive"), os.path.join(work, "token")
    with open(token_file, "w") as f:
        f.write(TOKEN + "\n")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-I", os.path.join(POC, "receiver.py"), "--token-file", token_file,
                             "--archive-dir", archive, "--port", str(port), "--user-id", USER])
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        hr = "HKQuantityTypeIdentifierHeartRate"
        sys_, dia = "HKQuantityTypeIdentifierBloodPressureSystolic", "HKQuantityTypeIdentifierBloodPressureDiastolic"
        sleep = "HKCategoryTypeIdentifierSleepAnalysis"
        t = 1765000000000.25
        batch1 = [header("11111111-0000-4000-8000-000000000001", samples=5),
                  sample("AAAAAAAA-0000-4000-8000-000000000001", hr, t, value=61, unit="count/min"),
                  sample("AAAAAAAA-0000-4000-8000-000000000002", sys_, t, value=120, unit="mmHg"),
                  sample("AAAAAAAA-0000-4000-8000-000000000003", dia, t, value=80, unit="mmHg"),
                  sample("AAAAAAAA-0000-4000-8000-000000000004", sys_, t + 1e6, value=118, unit="mmHg"),
                  sample("AAAAAAAA-0000-4000-8000-000000000005", sleep, t, kind="category", category=4)]
        check(post(port, batch1) == 200, "batch with heart rate, blood pressure and sleep -> 200")
        check(post(port, batch1) == 200, "replay of the same batch -> 200")
        stored = sorted(os.listdir(os.path.join(archive, USER)))
        check(stored == ["11111111-0000-4000-8000-000000000001.meta.json",
                         "11111111-0000-4000-8000-000000000001.ndjson.gz"], f"archived once: {stored}")
        deletion = [header("11111111-0000-4000-8000-000000000002", deletions=1),
                    {"deleted": {"uuid": "aaaaaaaa-0000-4000-8000-000000000001", "type": hr}}]
        check(post(port, deletion) == 200, "deletion batch -> 200")
        rewrite = [header("11111111-0000-4000-8000-000000000008", samples=1, deletions=2),
                   sample("AAAAAAAA-0000-4000-8000-00000000000a", sys_, t, value=120, unit="mmHg"),
                   {"deleted": {"uuid": "AAAAAAAA-0000-4000-8000-000000000002", "type": sys_}},
                   {"deleted": {"uuid": "AAAAAAAA-0000-4000-8000-0000000000ff", "type": sys_}}]
        check(post(port, rewrite) == 200, "rewrite under a new UUID -> 200")
        check(post(port, [header("11111111-0000-4000-8000-000000000003", reason="manual")]) == 200, "probe -> 200")
        steps = "HKQuantityTypeIdentifierStepCount"
        two_sources = [header("11111111-0000-4000-8000-000000000007", samples=2),
                       sample("AAAAAAAA-0000-4000-8000-000000000008", steps, t, value=50, unit="count",
                              end=t + 3_600_000),
                       sample("AAAAAAAA-0000-4000-8000-000000000009", steps, t + 1_800_000, value=40, unit="count",
                              end=t + 5_400_000, sourceName="Example Phone", sourceBundleID="com.example.phone")]
        check(post(port, two_sources) == 200, "steps from two sources -> 200")
        mass = "HKQuantityTypeIdentifierBodyMass"
        weights = [header("11111111-0000-4000-8000-000000000009", samples=3),
                   sample("AAAAAAAA-0000-4000-8000-00000000000b", mass, t, value=70.0, unit="kg", end=t,
                          metadata={"HKMetadataKeySyncIdentifier": "1765000000000_42", "HKMetadataKeySyncVersion": 1}),
                   sample("AAAAAAAA-0000-4000-8000-00000000000c", mass, t + 120000, value=70.0, unit="kg", end=t + 120000,
                          sourceName="Example Scale", sourceBundleID="com.example.scale",
                          metadata={"HKMetadataKeySyncIdentifier": "3F2504E0-4F89-41D3-9A0C-0305E82C3301"}),
                   sample("AAAAAAAA-0000-4000-8000-00000000000d", mass, t + 600000, value=71.5, unit="kg", end=t + 600000,
                          sourceName="Example Scale", sourceBundleID="com.example.scale")]
        check(post(port, weights) == 200, "weights from two sources -> 200")
        check(post(port, batch1, token="wrong-token-0000000000") == 401, "wrong token -> 401")
        other = {"X-User-ID": "0b0e0a0d-0000-4000-8000-000000000bad"}
        check(post(port, [header("11111111-0000-4000-8000-000000000004")], headers=other) == 403, "other user -> 403")
        check(post(port, batch1, headers={"X-Puls-Protocol": "2"}) == 400, "protocol 2 -> 400")
        bad_kind = [header("11111111-0000-4000-8000-000000000005", samples=1),
                    sample("AAAAAAAA-0000-4000-8000-000000000006", hr, t, kind="mystery")]
        check(post(port, bad_kind) == 400, "unknown kind -> 400")
        short = [header("11111111-0000-4000-8000-000000000006", samples=2),
                 sample("AAAAAAAA-0000-4000-8000-000000000007", hr, t, value=60, unit="count/min")]
        check(post(port, short) == 400, "fewer lines than declared -> 400")
        check(not os.path.exists(os.path.join(archive, USER, "11111111-0000-4000-8000-000000000006.ndjson.gz")),
              "refused batch not archived")
        with gzip.open(os.path.join(archive, USER, "11111111-0000-4000-8000-000000000001.ndjson.gz"), "rt") as f:
            check(len([l for l in f if l.strip()]) == 6, "archive keeps the batch verbatim (header + 5 lines)")

        out = subprocess.run([sys.executable, "-I", os.path.join(POC, "summarize.py"), archive],
                             capture_output=True, text=True, check=True).stdout
        print(out)
        check("batches 6, samples kept 9, removed by deletions 2, deletions of samples never received 1" in out, "summary counts batches and deletions")
        check("1 pairs, 1 systolic and 0 diastolic unpaired" in out, "summary pairs blood pressure by source and time")
        check("stage codes: deep ×1" in out, "summary names sleep stage codes")
        check("Example Watch App [com.example.watch]" in out, "summary lists sources")
        check("wake triggers: observer ×6" in out, "summary counts wake triggers")
        check("deletions: 1 removed a received sample (1 of them re-sent unchanged under a new UUID); "
              "from com.example.watch ×1; 1 for samples never received" in out, "summary measures rewrites")
        check("sync identifier shapes: digits13_digits2 ×1, uuid ×1" in out, "summary shows identifier shapes")
        check("1765000000000_42" not in out, "summary hides identifier content")
        check("within 15 min: 2 pairs, 1 with equal values" in out, "summary finds near-coincident weights")
        check("time covered by more than one source: 0.5 h of 1.5 h" in out, "summary measures cross-source overlap")
        check(" 61" not in out and " 120" not in out and "70.0" not in out, "summary prints no measured values")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
