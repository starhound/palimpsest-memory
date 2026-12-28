#!/usr/bin/env python3
"""Evaluate opt-in fused abstention on frozen public development cases only."""
from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path
from time import perf_counter

from evaluation.native_fusion_development import DOCS, LANES, QUERIES
from evaluation.retrieval_acceptance_v022 import DEVELOPMENT_CASES, evaluate, fixture_identity
from palimpsest.cognition import Native
from palimpsest.domains.cognition import cog_token
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def p95(values):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(.95 * len(ordered)) - 1], 3)


def main():
    setup_start = perf_counter()
    encoder = cog_token.OnnxMiniLMEncoder(cog_token.default_model_dir())
    model_setup_ms = (perf_counter() - setup_start) * 1000
    cold_ms, warm_ms, rows, unavailable = [], [], [], []
    with tempfile.TemporaryDirectory(prefix="native-abstention-v022-") as home:
        for case in DEVELOPMENT_CASES:
            store = Store(Path(home) / f"{case['id']}.db", "demo", "desk")
            actor = CredentialRegistry(store).provision("one", "test", "desk")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = encoder
            source._fused_dense_encoder_key = (
                str(Path(cog_token.default_model_dir()).resolve()),
                cog_token.OnnxMiniLMEncoder.name,
            )
            names = {}
            for name, content in DOCS.items():
                extra = ({"visibility": "private", "owner_agent": "other", "owner_deployment": "test"}
                         if name == "hidden" else {})
                date = "2024-01-08" if name == "mem-tide" else "2024-01-01"
                saved = remember_verified(store, content, "user", t_valid=date + "T12:00:00Z", **extra)
                names[saved["id"]] = name
            query = QUERIES[case["id"]]
            start = perf_counter()
            result = source.fused_candidates(query, lanes=LANES, abstain=True)
            elapsed = (perf_counter() - start) * 1000
            cold_ms.append(elapsed)
            start = perf_counter()
            repeated = source.fused_candidates(query, lanes=LANES, abstain=True)
            warm_ms.append((perf_counter() - start) * 1000)
            if result["status"] == "unavailable" or repeated["status"] == "unavailable":
                unavailable.append(case["id"])
                continue
            if repeated != result:
                raise RuntimeError(f"nondeterministic abstention result for {case['id']}")
            if result["status"] not in {"supported", "abstained"}:
                raise RuntimeError(f"unexpected decision status for {case['id']}")
            ids = [names[row["id"]] for row in result["results"]]
            revisions = {}
            if result["results"]:
                _, fresh = source.snapshot([row["id"] for row in result["results"]], partial=True)
                revisions = {row["id"]: row["revision"] for row in fresh}
            rows.append({
                "case_id": case["id"], "backend": "native-abstention",
                "returned_ids": ids, "latency_ms": elapsed,
                "stale_returns": sum(revisions.get(row["id"]) != row["revision"] for row in result["results"]),
                "unauthorized_returns": ids.count("hidden"),
            })
    report = {
        "fixture_and_runner": fixture_identity(__file__),
        "protocol": "retrieval-acceptance-v022-v1; existing scorer and thresholds unchanged",
        "mode": "fused_candidates(abstain=True)",
        "model_setup": {"status": "ready", "model": encoder.name, "fingerprint": encoder.fingerprint,
                        "setup_ms": round(model_setup_ms, 3), "reused_encoder_instance": True},
        "cold_index_latency_ms": {"p95": p95(cold_ms), "n": len(cold_ms)},
        "warm_latency_ms": {"p95": p95(warm_ms), "n": len(warm_ms)},
        "unavailable_cases": unavailable,
        "evaluation": evaluate(DEVELOPMENT_CASES, rows) if not unavailable else None,
        "scored_case_count": len(rows),
    }
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2 if unavailable else 0


if __name__ == "__main__":
    raise SystemExit(main())
