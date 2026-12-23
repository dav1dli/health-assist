#!/usr/bin/env python3
"""Summarize the batches archived by receiver.py: what arrived, from which sources, how often.

    summarize.py ARCHIVE_DIR

Replays every user's batches in arrival order (samples insert-if-absent by UUID, deletions
remove), then prints per type: samples, days, samples per day, sources, devices, units,
metadata keys, time zone context, sleep stage codes, blood pressure pairing, and the upload
times and wake triggers. Prints counts and identifiers only, never measured values.
Standard library only.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone

SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
SLEEP_CODES = {0: "inBed", 1: "asleepUnspecified", 2: "awake", 3: "core", 4: "deep", 5: "REM"}
SYS, DIA = "HKQuantityTypeIdentifierBloodPressureSystolic", "HKQuantityTypeIdentifierBloodPressureDiastolic"


def short(type_id: str) -> str:
    for prefix in ("HKQuantityTypeIdentifier", "HKCategoryTypeIdentifier", "HKWorkoutTypeIdentifier"):
        if type_id.startswith(prefix) and len(type_id) > len(prefix):
            return type_id[len(prefix):]
    return type_id


def utc(ms: float) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def load_user(directory: str):
    metas = []
    for name in os.listdir(directory):
        if name.endswith(".meta.json") and os.path.exists(os.path.join(directory, name[:-10] + ".ndjson.gz")):
            with open(os.path.join(directory, name), encoding="utf-8") as f:
                metas.append(json.load(f))
    metas.sort(key=lambda m: m["receivedAt"])
    samples, deletions = {}, []  # deletions: (type, the removed sample or None when unknown)
    for meta in metas:
        with gzip.open(os.path.join(directory, str(meta["batchID"]).lower() + ".ndjson.gz"), "rt", encoding="utf-8") as f:
            lines = [json.loads(l) for l in f if l.strip()][1:]
        for line in lines:
            if "kind" in line and "uuid" in line:
                samples.setdefault(line["uuid"].lower(), line)
            elif "deleted" in line:
                deletions.append((line["deleted"]["type"], samples.pop(line["deleted"]["uuid"].lower(), None)))
    return metas, samples, deletions


def content_key(s: dict) -> tuple:
    """Same measurement regardless of UUID: type, source, interval, value or category."""
    return (s["type"], s.get("sourceBundleID"), s["start"], s.get("end") or s["start"], s.get("value"), s.get("category"))


def overlap_ms(rows: list) -> tuple[float, float]:
    """Time covered by any sample interval, and by intervals of two or more different sources."""
    events = []
    for s in rows:
        start, end = s["start"], s.get("end") or s["start"]
        if end > start:
            source = s.get("sourceBundleID")
            events += [(start, 1, source), (end, -1, source)]
    events.sort(key=lambda e: (e[0], e[1]))
    active, covered, multi, prev = Counter(), 0.0, 0.0, None
    for t, delta, source in events:
        if prev is not None and t > prev:
            sources = sum(1 for n in active.values() if n > 0)
            covered += (t - prev) if sources else 0
            multi += (t - prev) if sources > 1 else 0
        active[source] += delta
        prev = t
    return covered, multi


def id_shape(value) -> str:
    """Shape of an identifier without its content: uuid, hex32, digits13, or parts joined by separators."""
    text = str(value)
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text):
        return "uuid"
    parts = re.split(r"([^0-9A-Za-z]+)", text)
    out = []
    for part in parts:
        if not part:
            continue
        if re.fullmatch(r"[^0-9A-Za-z]+", part):
            out.append(part)
        elif part.isdigit():
            out.append(f"digits{len(part)}")
        elif re.fullmatch(r"[0-9a-fA-F]+", part):
            out.append(f"hex{len(part)}")
        else:
            out.append(f"alnum{len(part)}")
    return "".join(out)


def near_pairs(rows: list, window_ms: float = 15 * 60000) -> tuple[int, int]:
    """Pairs of samples from different sources starting within the window; and those with equal values."""
    ordered = sorted(rows, key=lambda s: s["start"])
    pairs = equal = 0
    for i, a in enumerate(ordered):
        for b in ordered[i + 1:]:
            if b["start"] - a["start"] > window_ms:
                break
            if a.get("sourceBundleID") != b.get("sourceBundleID"):
                pairs += 1
                va, vb = a.get("value"), b.get("value")
                equal += va is not None and vb is not None and abs(va - vb) < 0.05
    return pairs, equal


def print_counter(label: str, counter: Counter, limit: int = 6) -> None:
    if counter:
        items = ", ".join(f"{k} ×{v}" for k, v in counter.most_common(limit))
        more = f" (+{len(counter) - limit} more)" if len(counter) > limit else ""
        print(f"    {label}: {items}{more}")


def summarize_user(user: str, metas: list, samples: dict, deletions: list) -> None:
    removed = sum(1 for _, d in deletions if d is not None)
    print(f"user {user}")
    print(f"  batches {len(metas)}, samples kept {len(samples)}, removed by deletions {removed}, "
          f"deletions of samples never received {len(deletions) - removed}")
    kept = Counter(content_key(s) for s in samples.values())
    deletion_stats = defaultdict(Counter)
    for type_id, d in deletions:
        stats = deletion_stats[type_id]
        if d is None:
            stats["unknown"] += 1
        else:
            stats["removed"] += 1
            stats["resent"] += kept[content_key(d)] > 0
            stats[f"removed from {d.get('sourceBundleID')}"] += 1
    print_counter("reasons", Counter(m["reason"] for m in metas))
    print_counter("wake triggers", Counter(m.get("wakeTrigger") or "-" for m in metas))
    per_day = Counter(datetime.fromtimestamp(m["receivedAt"], tz=timezone.utc).strftime("%Y-%m-%d") for m in metas)
    print_counter("uploads per UTC day", Counter(dict(sorted(per_day.items())[-10:])), 10)
    hours = Counter(datetime.fromtimestamp(m["receivedAt"], tz=timezone.utc).strftime("%H") for m in metas
                    if m.get("wakeTrigger") in ("observer", "backgroundProcessing", "backgroundContinued"))
    print_counter("background uploads by UTC hour", Counter(dict(sorted(hours.items()))), 24)

    by_type = defaultdict(list)
    for s in samples.values():
        by_type[s["type"]].append(s)
    for type_id in sorted(by_type):
        rows = by_type[type_id]
        days = Counter(utc(s["start"]).strftime("%Y-%m-%d") for s in rows)
        first, last = min(days), max(days)
        print(f"  {short(type_id)} ({rows[0]['kind']}): {len(rows)} samples, {len(days)} days {first}..{last}, "
              f"per day avg {len(rows) / len(days):.0f} max {max(days.values())}")
        print_counter("sources", Counter(f"{s.get('sourceName')} [{s.get('sourceBundleID')}]" for s in rows))
        print_counter("devices", Counter(str(s.get("device")) for s in rows))
        print_counter("units", Counter(str(s.get("unit")) for s in rows if s["kind"] == "quantity"))
        print_counter("metadata keys", Counter(k for s in rows for k in (s.get("metadata") or {})), 10)
        print_counter("time zone context", Counter(
            f"{(s.get('startContext') or {}).get('timeZoneID')} ({(s.get('startContext') or {}).get('source')})"
            for s in rows))
        sources_at = defaultdict(set)
        for s in rows:
            sources_at[s["start"]].add(s.get("sourceBundleID"))
        cross_source = sum(1 for bundles in sources_at.values() if len(bundles) > 1)
        if cross_source:
            print(f"    instants with samples from more than one source: {cross_source}")
        print_counter("sync identifier shapes", Counter(
            id_shape(s["metadata"]["HKMetadataKeySyncIdentifier"]) for s in rows
            if "HKMetadataKeySyncIdentifier" in (s.get("metadata") or {})), 4)
        if len({s.get("sourceBundleID") for s in rows}) > 1 and \
                sum(1 for s in rows if (s.get("end") or s["start"]) == s["start"]) * 2 > len(rows):
            pairs, equal = near_pairs(rows)
            print(f"    samples from different sources within 15 min: {pairs} pairs, {equal} with equal values")
        stats = deletion_stats.get(type_id)
        if stats:
            sources = ", ".join(f"{k[13:]} ×{v}" for k, v in stats.items() if k.startswith("removed from "))
            print(f"    deletions: {stats['removed']} removed a received sample ({stats['resent']} of them re-sent "
                  f"unchanged under a new UUID){'; from ' + sources if sources else ''}; {stats['unknown']} for "
                  f"samples never received")
        covered, multi = overlap_ms(rows)
        if multi:
            print(f"    time covered by more than one source: {multi / 3.6e6:.1f} h of {covered / 3.6e6:.1f} h")
        if type_id == SLEEP:
            print_counter("stage codes", Counter(SLEEP_CODES.get(s.get("category"), s.get("category")) for s in rows))
            durations = [(s.get("end") or s["start"]) - s["start"] for s in rows]
            print(f"    interval minutes: min {min(durations) / 60000:.0f}, max {max(durations) / 60000:.0f}")

    if SYS in by_type or DIA in by_type:
        key = lambda s: (s.get("sourceBundleID"), s["start"], s.get("end") or s["start"])
        systolic = Counter(key(s) for s in by_type.get(SYS, []))
        diastolic = Counter(key(s) for s in by_type.get(DIA, []))
        paired = sum(min(n, diastolic[k]) for k, n in systolic.items())
        print(f"  blood pressure pairing by (source, start, end): {paired} pairs, "
              f"{sum(systolic.values()) - paired} systolic and {sum(diastolic.values()) - paired} diastolic unpaired")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    root = sys.argv[1]
    users = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    if not users:
        print("no batches archived yet")
    for user in users:
        summarize_user(user, *load_user(os.path.join(root, user)))


if __name__ == "__main__":
    main()
