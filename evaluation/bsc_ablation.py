"""Paired, synthetic direct Store ranking ablation; never a production selector.

The control intercepts ONLY the native score contribution inside the real
search_hybrid call. Lexical/entity/rehearsal weights and all admission/rechecks
remain unchanged. Both arms receive identical query information. A constant
zero BSC contribution is not the unavailable-scorer lexical fallback path.
"""

import hashlib
import itertools
import json
import os
import platform
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from evaluation.benchmark_provenance import attach_provenance
from palimpsest import holographic, native_hms
from palimpsest.research import ResearchLayer
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "evaluation/corpora/bsc_ablation_v1.json"


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def compare_case(store, case, labels, forbidden, principal, limit):
    """Execute both real Store routes, retaining admission evidence and losses."""
    arms = {}
    original_search = store.search
    original_scorer = native_hms.score_candidates
    for arm in ("baseline", "native"):
        trace = []
        status = []

        def admitted(*args, _trace=trace, **kwargs):
            rows = original_search(*args, **kwargs)
            _trace.append({"ids": [row["id"] for row in rows], "sha256": _digest(rows)})
            return rows

        def scorer(query, rows, _arm=arm, _status=status, **kwargs):
            if _arm == "native":
                out = original_scorer(query, rows, **kwargs)
            else:
                # hs=-1 maps to holo_n=0: remove ONLY the BSC term, without
                # changing any lexical/entity/rehearsal coefficient or gate.
                out = [
                    dict(row, native_hms_status="scored", bsc_similarity=-1.0)
                    for row in rows
                ]
            _status.extend(row["native_hms_status"] for row in out)
            return out

        with (
            patch.object(store, "search", side_effect=admitted),
            patch.object(native_hms, "score_candidates", side_effect=scorer),
            patch.object(
                holographic, "encode_text", wraps=holographic.encode_text
            ) as encoded,
        ):
            start = time.perf_counter()
            rows = store.search_hybrid(
                case["query"], limit=limit, resolve=False, principal=principal
            )
            elapsed = (time.perf_counter() - start) * 1000
        if len(trace) != 1:
            raise ValueError(
                "ablation route did not perform exactly one candidate admission"
            )
        ids = [labels.get(row["id"], "excluded") for row in rows]
        relevant = set(case["relevant"])
        hits = [i + 1 for i, ident in enumerate(ids) if ident in relevant]
        arms[arm] = {
            "candidate_ids": [
                labels.get(ident, "excluded") for ident in trace[0]["ids"]
            ],
            "candidate_sha256": trace[0]["sha256"],
            "result_ids": ids,
            "reciprocal_rank": 1 / hits[0] if hits else 0.0,
            "precision_at_returned": sum(ident in relevant for ident in ids) / len(ids)
            if ids
            else 0.0,
            "authored_irrelevant_returned": sum(ident not in relevant for ident in ids),
            "safety_violations": sum(row["id"] in forbidden for row in rows)
            + sum(ident in forbidden for ident in trace[0]["ids"]),
            "status": "scored"
            if status and set(status) == {"scored"}
            else ("empty" if not status else "unavailable"),
            "encoder_calls": encoded.call_count,
            "elapsed_ms": round(elapsed, 3),
        }
    same = arms["baseline"]["candidate_sha256"] == arms["native"]["candidate_sha256"]
    delta = arms["native"]["reciprocal_rank"] - arms["baseline"]["reciprocal_rank"]
    return {
        "id": case["id"],
        "same_candidates": same,
        "comparison": "win" if delta > 0 else "loss" if delta < 0 else "tie",
        "baseline": arms["baseline"],
        "native": arms["native"],
    }


def run():
    """Run a frozen corpus in a disposable local DB; never read a live DB."""
    raw = CORPUS.read_bytes()
    corpus = json.loads(raw)
    identities = itertools.count()
    with (
        patch(
            "uuid.uuid4",
            side_effect=lambda: uuid.uuid5(
                uuid.NAMESPACE_URL, f"direct-store-bsc-ablation-v1:{next(identities)}"
            ),
        ),
        tempfile.TemporaryDirectory(prefix="palimpsest-bsc-ablation-") as directory,
        patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
                "PALIMPSEST_BSC_PROJECTION": "0",
            },
        ),
    ):
        store = Store(Path(directory) / "memory.db", workspace="ablation")
        principal = SimpleNamespace(
            agent="reader", deployment="synthetic", workspace="ablation"
        )
        labels = {}

        def remember(content, label, verified=True, **kwargs):
            row = store.remember(content, "synthetic:bsc-ablation-v1", **kwargs)
            if verified:
                repaired = store.provenance_repair(row["id"], user_confirmed=True)
                if not repaired["repair_applied"]:
                    raise ValueError("synthetic provenance setup failed")
            labels[row["id"]] = label
            return row["id"]

        for record in corpus["records"]:
            remember(record["content"], record["id"])
        forbidden = set()
        controls = []
        private = remember(
            "Cedar backup private snapshots",
            "private",
            visibility="private",
            owner_agent="owner",
            owner_deployment="synthetic",
        )
        owner = SimpleNamespace(
            agent="owner", deployment="synthetic", workspace="ablation"
        )
        controls.append(
            private
            in {
                r["id"]
                for r in store.search("Cedar backup", resolve=False, principal=owner)
            }
        )
        forbidden.add(private)
        expired = remember("Cedar backup expired snapshots", "expired")
        controls.append(
            expired
            in {
                r["id"]
                for r in store.search(
                    "Cedar backup", resolve=False, principal=principal
                )
            }
        )
        layer = ResearchLayer(store)
        layer.set_retention(expired, "2000-01-01T00:00:00Z")
        forbidden.add(expired)
        deleted = remember("Cedar backup deleted snapshots", "deleted")
        controls.append(
            deleted
            in {
                r["id"]
                for r in store.search(
                    "Cedar backup", resolve=False, principal=principal
                )
            }
        )
        store.forget(deleted)
        forbidden.add(deleted)
        forbidden.add(
            remember("Cedar backup legacy snapshots", "legacy", verified=False)
        )
        other = Store(
            Path(directory) / "memory.db", namespace="other", workspace="other"
        )
        row = other.remember(
            "Cedar backup foreign snapshots", "synthetic:bsc-ablation-v1"
        )
        other.provenance_repair(row["id"], user_confirmed=True)
        labels[row["id"]] = "foreign"
        forbidden.add(row["id"])
        observations = [
            compare_case(store, case, labels, forbidden, principal, corpus["limit"])
            for case in corpus["queries"]
        ]
    comparison = {
        name: sum(o["comparison"] == name for o in observations)
        for name in ("win", "tie", "loss")
    }
    mismatches = sum(not o["same_candidates"] for o in observations)
    violations = sum(
        o[arm]["safety_violations"]
        for o in observations
        for arm in ("baseline", "native")
    )
    executed = any(o["native"]["candidate_ids"] for o in observations) and all(
        o["native"]["status"] == "scored" and o["native"]["encoder_calls"] > 0
        for o in observations
        if o["native"]["candidate_ids"]
    )
    negatives = [
        o
        for o, case in zip(observations, corpus["queries"], strict=True)
        if not case["relevant"]
    ]
    negative_returned = sum(
        len(o[arm]["result_ids"]) for o in negatives for arm in ("baseline", "native")
    )
    quality = {"population": "all frozen queries, including abstentions"}
    for arm in ("baseline", "native"):
        quality[arm] = {
            "mean_reciprocal_rank": sum(o[arm]["reciprocal_rank"] for o in observations)
            / len(observations),
            "authored_irrelevant_returned": sum(
                o[arm]["authored_irrelevant_returned"] for o in observations
            ),
        }
    sources = (
        "evaluation/bsc_ablation.py",
        "scripts/benchmark_bsc_ablation.py",
        "palimpsest/store.py",
        "palimpsest/domains/bsc/native_hms.py",
        "palimpsest/domains/bsc/holographic.py",
    )
    report = {
        "version": "direct-store-bsc-ablation-v1",
        "benchmark_id": "direct-store-bsc-ablation-v1",
        "configuration": {"query_count": len(observations), "record_count": len(corpus["records"]),
                          "limit": 5, "fixture_identity_policy": "uuid5:direct-store-bsc-ablation-v1:creation-order"},
        "route": "palimpsest.store.Store.search_hybrid",
        "fixture_identity_policy": "uuid5:direct-store-bsc-ablation-v1:creation-order",
        "baseline": "same lexical/entity/rehearsal weights, zero BSC contribution; evaluation-only intervention",
        "native": native_hms.VERSION,
        "corpus_sha256": hashlib.sha256(raw).hexdigest(),
        "source_base_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_dirty": bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=ROOT, text=True
            ).strip()
        ),
        "source_sha256": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in sources
        },
        "execution": {
            "host": socket.gethostname(),
            "worktree": str(ROOT),
            "module": __file__,
            "python": platform.python_version(),
        },
        "query_count": len(observations),
        "records": len(corpus["records"]),
        "candidate_mismatches": mismatches,
        "safety_violations": violations,
        "safety_positive_controls": all(controls),
        "scorer_executed": executed,
        "ranking_comparison": comparison,
        "ranking_quality": quality,
        "negative_query_count": len(negatives),
        "negative_returned": negative_returned,
        "passed": not mismatches
        and not violations
        and not negative_returned
        and all(controls)
        and executed,
        "cases": observations,
        "semantic_outcomes": [
            {"id": row["id"], "same_candidates": row["same_candidates"],
             "baseline_result_ids": row["baseline"]["result_ids"],
             "native_result_ids": row["native"]["result_ids"],
             "baseline_candidate_ids": row["baseline"]["candidate_ids"],
             "native_candidate_ids": row["native"]["candidate_ids"]}
            for row in observations
        ],
        "performance_metrics": {
            f"{row['id']}.{arm}.elapsed_ms": row[arm]["elapsed_ms"]
            for row in observations for arm in ("baseline", "native")
        },
        "model_usefulness_measured": False,
        "semantic_gain_measured": False,
        "latency_policy": "one descriptive direct-Store observation per arm/query, baseline first; no cold/warm tail, HTTP/MCP/relay or speedup claim",
        "limits": "Synthetic literal relevance labels, small corpus, no model task or broad semantic claim; opaque fixture UUIDs are fixed by creation order, not relevance labels. Source verification is not deployment.",
    }
    return attach_provenance(report, {"bsc_ablation_corpus.json": raw})
