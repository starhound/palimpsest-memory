#!/usr/bin/env python3
"""Opt-in synthetic scale benchmark for the real Store and cognition selector."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

from palimpsest.security import CredentialRegistry

from palimpsest import cognition
from palimpsest.store import Store

TIERS = (1_000, 10_000, 100_000)


def make_fixture(size: int, seed: int) -> list[tuple[str, str, str]]:
    rng = random.Random(seed)
    rows = [(f"synthetic observation {i:07d} topic-{rng.randrange(1000):04d}", "scope-a", "current")
            for i in range(size)]
    rows[-1] = ("distinctive beyond-prefix answer cobalt-orbit-7391", "scope-a", "current")
    rows[-2] = ("stale revision replaced text amber-archive-1824", "scope-a", "unverifiable")
    rows[-3] = ("distinctive cross-scope answer violet-bridge-2836", "scope-b", "current")
    return rows


def digest_fixture(rows: list[tuple[str, str, str]]) -> str:
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def check_resource_gate(size: int, *, available_bytes: int, free_disk_bytes: int,
                        allow_large: bool = False) -> None:
    if size > 100_000 and (not allow_large or available_bytes < 16 * 1024**3
                           or free_disk_bytes < 50 * 1024**3):
        raise ValueError("resource gate: >100k requires --allow-large, >=16 GiB available RAM and >=50 GiB free disk")


def headroom() -> tuple[int, int]:
    return (int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")),
            shutil.disk_usage(tempfile.gettempdir()).free)


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, int(__import__("math").ceil(len(ordered) * fraction) - 1)))]


def summarize(latencies: list[float], hits: list[bool]) -> dict:
    return {"latency_ms": {"p50": round(statistics.median(latencies), 3),
                            "p95": round(percentile(latencies, .95), 3),
                            "p99": round(percentile(latencies, .99), 3)},
            "retrieval_quality": {"hit_rate": round(sum(hits) / len(hits), 4),
                                  "correct": sum(hits), "queries": len(hits)}}


def run_tier(size: int, seed: int, repeats: int = 5) -> dict:
    rows = make_fixture(size, seed)
    fixture_digest = digest_fixture(rows)
    queries = (("beyond_prefix", "cobalt-orbit-7391", "scope-a", True),
               ("absent", "absent-answer-0000", "scope-a", False),
               ("stale_revision", "amber-archive-1824", "scope-a", False),
               ("superseding_revision", "slate-harbor-4492", "scope-a", True),
               ("cross_scope", "violet-bridge-2836", "scope-a", False))
    with tempfile.TemporaryDirectory(prefix="pal-cognition-bench-") as temp:
        root = Path(temp)
        store = Store(root / "native.sqlite3", "bench", "scope-a")
        registry = CredentialRegistry(store)
        actor = registry.provision("benchmark", "synthetic", "scope-a", "admin")
        control_ids = {}
        started = time.perf_counter()
        with store.transaction() as db:
            for content, scope, stale in rows:
                workspace = "scope-b" if scope == "scope-b" else "scope-a"
                if stale != "current":
                    parent = store._insert(db, content, "synthetic-benchmark", "general", visibility="global",
                                           provenance_status="verified", provenance_ref="synthetic://fixture",
                                           provenance_hash=hashlib.sha256(content.encode()).hexdigest(),
                                           provenance_version="fixture-v1")
                    control_ids["stale_revision"] = parent["id"]
                    store.correct(parent["id"], "current replacement text slate-harbor-4492", "synthetic-benchmark")
                    continue
                record = store._insert(db, content, "synthetic-benchmark", "general", visibility="global",
                                       provenance_status="verified", provenance_ref="synthetic://fixture",
                                       provenance_hash=hashlib.sha256(content.encode()).hexdigest(),
                                       provenance_version="fixture-v1")
                if workspace != store.workspace:
                    db.execute("UPDATE memories SET workspace=? WHERE id=?", (workspace, record["id"]))
                    control_ids["cross_scope"] = record["id"]
                elif "cobalt-orbit-7391" in content:
                    control_ids["beyond_prefix"] = record["id"]
        indexing_seconds = time.perf_counter() - started
        principal = registry.authenticate(actor["token"], "scope-a")
        successors = store.search("slate-harbor-4492", principal=principal, limit=10)
        control_ids["superseding_revision"] = next(row["id"] for row in successors
                                                   if row.get("content") == "current replacement text slate-harbor-4492")
        source = cognition.Native(store, actor["token"])
        other_store = Store(root / "native.sqlite3", "bench", "scope-b", initialize=False)
        other_actor = CredentialRegistry(other_store).provision("benchmark-scope-b", "synthetic", "scope-b", "admin")
        other_source = cognition.Native(other_store, other_actor["token"])
        eligible_refs = {
            "beyond_prefix": source.snapshot([control_ids["beyond_prefix"]])[1][0],
            "superseding_revision": source.snapshot([control_ids["superseding_revision"]])[1][0],
            "cross_scope": other_source.snapshot([control_ids["cross_scope"]])[1][0],
        }
        latencies, hits, controls = [], [], {}
        tracemalloc.start()
        for name, query, _scope, _expected in queries:
            results = []
            for _ in range(repeats):
                begin = time.perf_counter_ns()
                selection = source.select(query, {"max_ids": 32, "max_bytes": 8192})
                elapsed = (time.perf_counter_ns() - begin) / 1e6
                refs = selection["refs"] if selection.get("status") != "unavailable" else []
                ids = [ref["id"] for ref in refs]
                if name in ("beyond_prefix", "superseding_revision"):
                    target = eligible_refs[name]
                    hit = any(ref["id"] == target["id"] and ref["revision"] == target["revision"]
                              for ref in refs)
                elif name == "stale_revision":
                    hit = control_ids["stale_revision"] not in ids
                elif name == "cross_scope":
                    hit = control_ids["cross_scope"] not in ids
                else:
                    hit = not ids
                latencies.append(elapsed)
                hits.append(hit)
                results.append(hit)
            controls[name] = "pass" if all(results) else "fail"
        _, peak_memory = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        disk_bytes = sum(path.stat().st_size for path in root.glob("native.sqlite3*"))
        del source, registry, store
    return {"size": size, "seed": seed, "fixture_sha256": fixture_digest,
            "indexing_rate_records_per_second": round(size / max(indexing_seconds, 1e-9), 2),
            "indexing_seconds": round(indexing_seconds, 3), "concurrency": 1,
            "memory_peak_bytes_python_tracemalloc": peak_memory, "disk_bytes": disk_bytes,
            **summarize(latencies, hits), "controls": controls}


def capacity_estimates(receipts: list[dict]) -> dict:
    last = next(row for row in receipts if row["size"] == 100_000)
    rate = last["indexing_rate_records_per_second"]
    per_record = last["memory_peak_bytes_python_tracemalloc"] / last["size"]
    return {"method": "linear planning extrapolation from measured native 100k; not qualification",
            "1M": {"estimated_indexing_seconds": round(1_000_000 / rate, 1),
                   "estimated_python_peak_bytes": round(1_000_000 * per_record)},
            "10M": {"estimated_indexing_seconds": round(10_000_000 / rate, 1),
                    "estimated_python_peak_bytes": round(10_000_000 * per_record)},
            "gate": "explicit --allow-large, >=16 GiB available RAM, >=50 GiB free disk; run tiers sequentially"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=640064)
    parser.add_argument("--allow-large", action="store_true", help="permit gated >100k tiers when explicitly selected")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--include-million", action="store_true", help="add 1M only, excluding exploratory 10M")
    group.add_argument("--include-large", action="store_true", help="also run 1M and exploratory 10M tiers")
    args = parser.parse_args()
    if (args.include_large or args.include_million) and not args.allow_large:
        parser.error("large tiers require explicit --allow-large")
    available, free_disk = headroom()
    receipts = []
    sizes = (*TIERS, 1_000_000, 10_000_000) if args.include_large else TIERS
    if args.include_million:
        sizes = (*TIERS, 1_000_000)
    for size in sizes:
        ram, disk = headroom()
        check_resource_gate(size, available_bytes=ram, free_disk_bytes=disk,
                            allow_large=args.allow_large)
        receipts.append(run_tier(size, args.seed))
        print(json.dumps(receipts[-1], sort_keys=True), flush=True)
    report = {"environment": {"python": sys.version.split()[0], "platform": platform.platform(),
                              "available_ram_bytes_at_start": available, "free_disk_bytes_at_start": free_disk},
              "backend": "native Palimpsest Store + cognition.Native.select",
              "remote_baseline": "separate: scripts.benchmark_cognition_opensearch",
              "tiers": receipts, "capacity_estimates": capacity_estimates(receipts),
              "skipped_sizes": [label for n, label in ((1_000_000, "1M"), (10_000_000, "10M")) if n not in sizes]}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
