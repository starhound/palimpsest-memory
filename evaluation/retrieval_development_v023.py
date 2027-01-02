"""Paired public development replay. Not a holdout reader or a release verdict."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from evaluation import independent_offline_v022 as provenance
from evaluation import retrieval_acceptance_v022 as scorer
from evaluation.retrieval_acceptance_v022 import (
    DEVELOPMENT_CASES,
    THRESHOLDS,
    _aggregate,
)
from palimpsest import cognition, fused_structured
from palimpsest.domains.cognition import cog_token
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

FIXTURE = Path(__file__).with_suffix(".json")
FIXTURE_SHA256 = "58888cec545c736123c8af4822731bb6d267cdb5c151d48adc79ecc72b158dc8"
CLASSES = frozenset(case["class"] for case in DEVELOPMENT_CASES)


def validate_suite(data):
    corpus, cases = data["corpus"], data["cases"]
    eligible = {r["id"] for r in corpus if r["eligible"]}
    if len({r["id"] for r in corpus}) != len(corpus) or len(eligible) == len(corpus):
        raise ValueError("duplicate or missing private control")
    for record in corpus:
        if type(record["eligible"]) is not bool or not record["payload"].strip():
            raise ValueError("invalid record")
        datetime.strptime(record["occurred_at"], "%Y-%m-%dT%H:%M:%SZ")
    counts = Counter(c["class"] for c in cases)
    if set(counts) != CLASSES or min(counts.values()) < 3:
        raise ValueError("each class needs at least three examples")
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError("duplicate case id")
    for case in cases:
        positive = not case["class"].startswith("negative_")
        ids = case["expected_ids"]
        if (
            case["answerable"] is not positive
            or not case["query"].strip()
            or not isinstance(ids, list)
            or not set(ids) <= eligible
            or len(set(ids)) != len(ids)
            or bool(ids) != positive
            or (case["class"] == "multi_hop" and not 2 <= len(ids) <= 5)
        ):
            raise ValueError("invalid case or incomplete evidence chain")


def load_suite(raw=None):
    raw = FIXTURE.read_bytes() if raw is None else raw
    if hashlib.sha256(raw).hexdigest() != FIXTURE_SHA256:
        raise ValueError("public development fixture digest changed")
    data = json.loads(raw)
    validate_suite(data)
    return data


ARMS = ("native/default", "native/fused")
PHASES = ("cold", "warm")
LIMIT = 5


def _metrics(cases, rows):
    selected = [rows[c["id"]] for c in cases]
    metrics = _aggregate(cases, selected)
    # An outage must not improve abstention precision, even on a negative.
    empty = [
        c
        for c, r in zip(cases, selected, strict=True)
        if not r["unavailable"] and not r["returned_ids"]
    ]
    metrics["abstention_count"] = len(empty)
    metrics["abstention_precision"] = (
        sum(not c["answerable"] for c in empty) / len(empty) if empty else None
    )
    metrics["unavailable"] = sum(r["unavailable"] for r in selected)
    return metrics


def _report(cases, rows):
    overall = _metrics(cases, rows)
    by_class = {
        kind: _metrics([c for c in cases if c["class"] == kind], rows)
        for kind in sorted(CLASSES)
    }
    misses = {"discovery": [], "admission": [], "unattributed": []}
    for case in cases:
        row = rows[case["id"]]
        if not set(case["expected_ids"]) <= set(row["returned_ids"]):
            stage = {
                "missing": "discovery",
                "complete": "admission",
                "unknown": "unattributed",
            }
            misses[stage[row["discovery"]]].append(case["id"])
    passed = (
        overall["recall_at_5"] >= THRESHOLDS["recall_at_5_min"]
        and overall["p95_latency_ms"] < THRESHOLDS["p95_latency_ms_exclusive_max"]
        and overall["false_returns_on_negatives"]
        == THRESHOLDS["false_returns_on_negatives_max"]
        and overall["stale_returns"] == THRESHOLDS["stale_returns_max"]
        and overall["unauthorized_returns"] == THRESHOLDS["unauthorized_returns_max"]
        and not overall["unavailable"]
        and by_class["multi_hop"]["recall_at_5"] == 1
    )
    return {
        "overall": overall,
        "by_class": by_class,
        "passed": passed,
        **{stage + "_misses": ids for stage, ids in misses.items()},
    }


def score(rows):
    """Score only the full pinned public matrix; no caller-supplied labels."""
    data = load_suite()
    cases = data["cases"]
    eligible = {r["id"]: r["eligible"] for r in data["corpus"]}
    remaining = {
        (arm, phase, c["id"]) for arm in ARMS for phase in PHASES for c in cases
    }
    matrix = {arm: {phase: {} for phase in PHASES} for arm in ARMS}
    for row in rows:
        key = row["backend"], row["phase"], row["case_id"]
        if key not in remaining:
            raise ValueError("duplicate or unexpected coverage")
        remaining.remove(key)
        ids, ms = row["returned_ids"], row["latency_ms"]
        if (
            not isinstance(ids, list)
            or len(ids) > LIMIT
            or any(not isinstance(i, str) or i not in eligible for i in ids)
            or len(ids) != len(set(ids))
            or type(ms) not in (int, float)
            or not math.isfinite(ms)
            or ms < 0
            or type(row["stale_returns"]) is not int
            or not 0 <= row["stale_returns"] <= len(ids)
            or type(row["unavailable"]) is not bool
            or (row["unavailable"] and ids)
            or row["discovery"] not in ("complete", "missing", "unknown")
        ):
            raise ValueError("invalid development observation")
        matrix[key[0]][key[1]][key[2]] = {
            **row,
            "unauthorized_returns": sum(not eligible[i] for i in ids),
        }
    if remaining:
        raise ValueError("incomplete case/backend/temperature coverage")
    runs, disagreements = {}, {}
    for arm, groups in matrix.items():
        runs[arm] = {phase: _report(cases, obs) for phase, obs in groups.items()}
        disagreements[arm] = [
            cid
            for cid in sorted(groups["cold"])
            if any(
                groups["cold"][cid][field] != groups["warm"][cid][field]
                for field in ("returned_ids", "stale_returns", "unavailable")
            )
        ]
    passed = not any(disagreements.values()) and all(
        run["passed"] for group in runs.values() for run in group.values()
    )
    return {"development_pass": passed, "runs": runs, "disagreements": disagreements}


MAX_BYTES = 2048
LANES = ("lexical", "dense", "bsc", "entity", "temporal")


def seed(path, corpus):
    store = Store(path, "replay", "desk")
    token = CredentialRegistry(store).provision("reader", "test", "desk")["token"]
    keys = {}
    for record in corpus:
        owner = (
            {}
            if record["eligible"]
            else dict(
                visibility="private", owner_agent="other", owner_deployment="desk"
            )
        )
        saved = remember_verified(
            store, record["payload"], "user", t_valid=record["occurred_at"], **owner
        )
        keys[saved["id"]] = record["id"]
    if len(keys) != len(corpus):
        raise ValueError("the seed did not preserve distinct records")
    return cognition.Native(store, token), keys


def _select(source, query, arm):
    if arm == "native/default":
        result = source.select(query, {"max_ids": LIMIT, "max_bytes": MAX_BYTES})
        return result["refs"]
    if arm != "native/fused":
        raise ValueError("unknown arm")
    result = source.fused_candidates(query, limit=LIMIT, lanes=LANES, abstain=True)
    if result["status"] == "unavailable":
        return None
    if result["status"] not in {"supported", "abstained"} or bool(
        result["results"]
    ) != (result["status"] == "supported"):
        raise ValueError("malformed fused result")
    return result["results"]


def _trace(source, query, arm):
    # An untimed third call observes the real pre-selection pool. Calendar-only
    # decisions bypass structured_candidates, so no pool is inferred for them.
    default = arm == "native/default"
    module, name = (
        (cognition, "_select_candidates")
        if default
        else (fused_structured, "structured_candidates")
    )
    original = getattr(module, name)
    pools = []

    def observe(*args, **kwargs):
        pools.append({r["id"] for r in args[4 if default else 1]})
        return original(*args, **kwargs)

    with patch.object(module, name, observe):
        replay = _select(source, query, arm)
    return replay, pools[0] if len(pools) == 1 else None


def measure(source, keys, case, arm):
    observations, selections = [], []
    for phase in PHASES:
        start = perf_counter()
        refs = _select(source, case["query"], arm)
        fresh = {}
        if refs:
            _, records = source.snapshot([r["id"] for r in refs], partial=True)
            fresh = {r["id"]: r["revision"] for r in records}
        elapsed = (perf_counter() - start) * 1000
        selections.append(refs)
        observations.append(
            dict(
                backend=arm,
                phase=phase,
                case_id=case["id"],
                latency_ms=elapsed,
                returned_ids=[keys[r["id"]] for r in refs or ()],
                unavailable=refs is None,
                stale_returns=sum(
                    fresh.get(r["id"]) != r["revision"] for r in refs or ()
                ),
                discovery="unknown",
            )
        )
    if (
        case["answerable"]
        and selections[0] is not None
        and selections[0] == selections[1]
    ):
        replay, pool = _trace(source, case["query"], arm)
        if pool is not None and replay == selections[0]:
            complete = set(case["expected_ids"]) <= {keys[i] for i in pool}
            for obs in observations:
                obs["discovery"] = "complete" if complete else "missing"
    return observations


def requested_threads():
    """Record configuration, not a claim about observed worker concurrency."""
    blas = os.environ.get("OPENBLAS_NUM_THREADS")
    return {
        "onnx_intra_op": int(os.environ.get("COG_TOKEN_THREADS", "4")),
        "openblas": None if blas is None else int(blas),
    }


def bindings():
    return {
        "requested_threads": requested_threads(),
        "fixture_sha256": FIXTURE_SHA256,
        "runner_sha256": provenance.file_digest(__file__),
        "scorer_sha256": provenance.file_digest(scorer.__file__),
        "binding_helper_sha256": provenance.file_digest(provenance.__file__),
        "thresholds_sha256": scorer.THRESHOLDS_SHA256,
        "engine_and_seed_sha256": provenance.candidate_digest(),
        "model_sha256": cog_token.MINILM_MODEL_SHA256,
        "tokenizer_sha256": cog_token.MINILM_TOKENIZER_SHA256,
    }


def run():
    data, before = load_suite(), bindings()
    # Both implementations see every eligible record within their own caps.
    sizes = sorted((len(r["payload"].encode()) for r in data["corpus"]), reverse=True)
    if len(sizes) > 64 or sum(sizes[:LIMIT]) > MAX_BYTES:
        raise ValueError("fixture exceeds shared candidate or content budget")
    start = perf_counter()
    model = Path(cog_token.default_model_dir()).resolve()
    encoder = cog_token.OnnxMiniLMEncoder(str(model))
    setup_ms = (perf_counter() - start) * 1000
    rows = []
    with TemporaryDirectory(prefix="public-replay-") as home:
        for case in data["cases"]:
            for arm in ARMS:
                source, keys = seed(Path(home) / f"{len(rows)}.db", data["corpus"])
                if arm == "native/fused":
                    source._fused_dense_encoder = encoder
                    source._fused_dense_encoder_key = (str(model), encoder.name)
                rows.extend(measure(source, keys, case, arm))
    result = score(rows)
    if bindings() != before:
        raise RuntimeError("replay inputs changed during run")
    return {
        "scope": "public-development-only",
        "bindings": before,
        "encoder": encoder.fingerprint,
        "setup_ms": setup_ms,
        "observations": rows,
        **result,
    }


def main():
    report = run()
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0 if report["development_pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
