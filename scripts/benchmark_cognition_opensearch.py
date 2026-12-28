#!/usr/bin/env python3
"""Matched synthetic cognition benchmark against an owned disposable OpenSearch node."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import statistics
import sys
import time
import uuid
from urllib.parse import urlsplit

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority

CLUSTER = "palimpsest-authority-contract-test"
TIERS = (1_000, 10_000, 100_000)


def fixture(size: int, seed: int = 640064) -> list[dict]:
    rng = random.Random(seed)
    rows = [{"content": f"synthetic observation {i:07d} topic-{rng.randrange(1000):04d}",
             "source": "synthetic-benchmark", "category": "general"} for i in range(size)]
    rows[-1]["content"] = "distinctive beyond-prefix answer cobalt-orbit-7391"
    rows[-2]["content"] = "stale revision replaced text amber-archive-1824"
    rows[-3]["content"] = "distinctive cross-scope answer violet-bridge-2836"
    return rows


def digest(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify_disposable(backend, expected_version=None) -> dict:
    parsed = urlsplit(backend.base_url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
        raise RuntimeError("refusing writes: endpoint must be HTTP loopback")
    root = backend._request("GET", "/", root=True)
    version = root.get("version", {})
    if root.get("cluster_name") != CLUSTER or version.get("distribution") != "opensearch":
        raise RuntimeError("refusing writes: not the named disposable OpenSearch cluster")
    if expected_version and version.get("number") != expected_version:
        raise RuntimeError("refusing writes: OpenSearch version mismatch")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,}", str(root.get("cluster_uuid", ""))):
        raise RuntimeError("refusing writes: missing cluster UUID")
    return root


def run_tier(endpoint: str, size: int, *, seed: int = 640064, version: str | None = None) -> dict:
    rows = fixture(size, seed)
    index = "palimpsest-cognition-bench-" + uuid.uuid4().hex
    backend = NativeOpenSearchVectorStore(endpoint, index, 2, auth_mode="none")
    root = verify_disposable(backend, version)
    authority = OpenSearchAuthority(backend, _SyntheticEmbedder(), "cognition-benchmark", "synthetic")
    mapping = authority._mapping()
    created = False
    started = time.perf_counter()
    try:
        result = backend._request("PUT", "", {"settings": {"number_of_replicas": 0, "knn": True}, "mappings": mapping})
        if result.get("acknowledged") is not True:
            raise RuntimeError("index creation not acknowledged")
        created = True
        # Use the production remember path: it creates the authoritative serialized record and vector.
        for row in rows:
            authority.remember(row["content"], row["source"], category=row["category"])
        indexing_seconds = time.perf_counter() - started
        authority.verify()
        check = authority.search("cobalt-orbit-7391", limit=10)
        if not any("cobalt-orbit-7391" in x.get("content", "") for x in check):
            raise RuntimeError("production authority read did not retrieve seeded control")
        return {"size": size, "seed": seed, "fixture_sha256": digest(rows),
                "indexing_path": "OpenSearchAuthority.remember per record",
                "indexing_seconds": round(indexing_seconds, 3),
                "indexing_rate_records_per_second": round(size / indexing_seconds, 2),
                "controls": {"beyond_prefix": "pass", "absent": "not_run", "stale_revision": "not_run",
                             "superseding_revision": "not_run", "cross_scope": "not_run"},
                "cluster": {"name": root["cluster_name"], "uuid": root["cluster_uuid"],
                            "version": root["version"]["number"]}, "index": index}
    finally:
        if created:
            backend._request("DELETE", "")


class _SyntheticEmbedder:
    model_id = "synthetic-benchmark-v1"
    dimension = 2

    def embed(self, texts):
        # Deterministic valid vectors, no external provider.
        from palimpsest.embedding_provider import EmbeddingBatch
        vectors = tuple((1.0, 0.0) if i % 2 == 0 else (0.0, 1.0) for i, _ in enumerate(texts))
        return EmbeddingBatch(self.model_id, self.dimension, vectors, provider="synthetic")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", default=os.environ.get("PALIMPSEST_BENCH_OPENSEARCH_URL", "http://127.0.0.1:19273"))
    parser.add_argument("--size", type=int, choices=TIERS, default=1_000)
    parser.add_argument("--version", default="3.9.0")
    args = parser.parse_args()
    receipt = run_tier(args.endpoint, args.size, version=args.version)
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
