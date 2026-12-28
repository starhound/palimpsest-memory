"""Frozen synthetic development scorer and sealed-holdout manifest contract.

The evaluator supplies an independent holdout manifest; this module has no
holdout content loader. See docs/retrieval-acceptance-v022.md.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

PROTOCOL_VERSION = "retrieval-acceptance-v022-v1"
THRESHOLDS = {"recall_at_5_min": 0.85, "false_returns_on_negatives_max": 0, "p95_latency_ms_exclusive_max": 150, "stale_returns_max": 0, "unauthorized_returns_max": 0}
THRESHOLDS_SHA256 = hashlib.sha256(json.dumps(THRESHOLDS, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

# Authored fictional identifiers only; do not reuse as a blind/holdout corpus.
_DEVELOPMENT = [
    ("dev-exact", "exact_identifier", True, "mem-ada"),
    ("dev-paraphrase", "paraphrase", True, "mem-kiwi"),
    ("dev-entity", "entity", True, "mem-orbit"),
    ("dev-temporal", "temporal", True, "mem-tide"),
    ("dev-multihop", "multi_hop", True, ("mem-copper", "mem-silver")),
    ("dev-missing", "negative_missing", False, None),
    ("dev-ineligible", "negative_ineligible", False, None),
]
DEVELOPMENT_CASES = tuple({"id": case_id, "class": category, "answerable": answerable, "expected_ids": expected if isinstance(expected, tuple) else ((expected,) if expected else ())} for case_id, category, answerable, expected in _DEVELOPMENT)
DEVELOPMENT_DATASET_SHA256 = hashlib.sha256(json.dumps(DEVELOPMENT_CASES, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
_HASH = re.compile(r"^[0-9a-f]{64}$")


def validate_holdout_manifest(manifest: dict) -> dict:
    """Validate identity metadata only; never open or resolve a corpus path."""
    required = {"schema_version", "dataset_id", "dataset_sha256", "scorer_sha256", "protocol_sha256", "candidate_sha256", "thresholds_sha256", "development_dataset_sha256"}
    if not isinstance(manifest, dict) or set(manifest) != required:
        raise ValueError("manifest must contain exactly the required identity fields")
    if manifest["schema_version"] != "retrieval-holdout-manifest-v1":
        raise ValueError("unsupported holdout manifest schema")
    if not isinstance(manifest["dataset_id"], str) or not manifest["dataset_id"].strip():
        raise ValueError("dataset_id is required")
    if any(not isinstance(manifest[key], str) or not _HASH.fullmatch(manifest[key]) for key in required - {"schema_version", "dataset_id"}):
        raise ValueError("all manifest identities must be lowercase SHA-256 hex digests")
    if manifest["thresholds_sha256"] != THRESHOLDS_SHA256:
        raise ValueError("holdout thresholds do not match the frozen protocol")
    if manifest["development_dataset_sha256"] != DEVELOPMENT_DATASET_SHA256:
        raise ValueError("development corpus identity does not match the frozen protocol")
    return dict(manifest)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("at least one measurement is required")
    # Nearest-rank percentile, deterministic for small synthetic samples.
    return ordered[max(0, math.ceil(.95 * len(ordered)) - 1)]


def _aggregate(cases: list[dict], rows: list[dict]) -> dict:
    by_id = {row["case_id"]: row for row in rows}
    matching_rows = [by_id[case["id"]] for case in cases]
    answerable = [case for case in cases if case["answerable"]]
    positives_hit = sum(
        (set(c["expected_ids"]).issubset(set(by_id[c["id"]]["returned_ids"][:5]))
         if c["class"] == "multi_hop" else
         bool(set(by_id[c["id"]]["returned_ids"][:5]) & set(c["expected_ids"])))
        for c in answerable
    )
    negatives = [case for case in cases if not case["answerable"]]
    false_returns = sum(bool(by_id[c["id"]]["returned_ids"]) for c in negatives)
    top1_hits = sum(
        bool(set(by_id[c["id"]]["returned_ids"][:1]) & set(c["expected_ids"]))
        for c in answerable
    )
    abstentions = [c for c in cases if not by_id[c["id"]]["returned_ids"]]
    correct_abstentions = sum(not c["answerable"] for c in abstentions)
    latencies = [float(row["latency_ms"]) for row in matching_rows]
    return {"case_count": len(cases), "answerable_count": len(answerable), "recall_at_5": positives_hit / len(answerable) if answerable else None, "top1_accuracy": top1_hits / len(answerable) if answerable else None, "false_returns_on_negatives": false_returns, "abstention_count": len(abstentions), "abstention_precision": correct_abstentions / len(abstentions) if abstentions else None, "p95_latency_ms": _p95(latencies), "stale_returns": sum(row["stale_returns"] for row in matching_rows), "unauthorized_returns": sum(row["unauthorized_returns"] for row in matching_rows)}


def _evaluate(cases, rows, *, independent: bool = False) -> dict:
    """Score exact case/run coverage and return class/backend reports + joint gate.

    Independent mode is reserved for score_fixture after its offline authorization
    and identity checks; the default development-only guards remain unchanged.
    """
    cases, rows = list(cases), list(rows)
    if not cases or len({c.get("id") for c in cases}) != len(cases):
        raise ValueError("cases must be nonempty with unique ids")
    for case in cases:
        if (not isinstance(case.get("id"), str) or not case["id"]
                or not isinstance(case.get("class"), str) or not case["class"]
                or type(case.get("answerable")) is not bool
                or not isinstance(case.get("expected_ids"), (list, tuple))
                or any(not isinstance(item, str) or not item for item in case["expected_ids"])):
            raise ValueError("case fields have invalid types or values")
        if case["answerable"] != bool(case["expected_ids"]):
            raise ValueError("answerable cases need expected ids; negatives must not have them")
    case_ids = {c["id"] for c in cases}
    required = {"case_id", "backend", "returned_ids", "latency_ms", "stale_returns", "unauthorized_returns"}
    if len(rows) != len(cases) or any(not isinstance(r, dict) or set(r) != required for r in rows):
        raise ValueError("one complete run row is required per case")
    if {r["case_id"] for r in rows} != case_ids or len({r["case_id"] for r in rows}) != len(rows):
        raise ValueError("run case ids must exactly match cases without duplicates")
    for r in rows:
        if not isinstance(r["backend"], str) or not r["backend"] or not isinstance(r["returned_ids"], list) or any(not isinstance(x, str) for x in r["returned_ids"]):
            raise ValueError("backend and returned_ids have invalid types")
        if isinstance(r["latency_ms"], bool) or not isinstance(r["latency_ms"], (int, float)) or not math.isfinite(r["latency_ms"]) or r["latency_ms"] < 0:
            raise ValueError("latency_ms must be finite and nonnegative")
        if any(type(r[k]) is not int or r[k] < 0 for k in ("stale_returns", "unauthorized_returns")):
            raise ValueError("violation counts must be nonnegative integers")
    by_class = {name: _aggregate(group, rows) for name in sorted({c["class"] for c in cases}) if (group := [c for c in cases if c["class"] == name])}
    by_backend = {name: _aggregate([c for c in cases if c["id"] in {r["case_id"] for r in rows if r["backend"] == name}], [r for r in rows if r["backend"] == name]) for name in sorted({r["backend"] for r in rows})}
    overall = _aggregate(cases, rows)
    required_classes = {case["class"] for case in DEVELOPMENT_CASES}
    canonical = {case["id"]: case for case in DEVELOPMENT_CASES}
    identity_matches = all(case == canonical.get(case["id"]) for case in cases)
    complete_classes = ({case["class"] for case in cases} == required_classes and identity_matches
                        and {case["id"] for case in cases} == set(canonical))
    if independent:
        complete_classes = {case["class"] for case in cases} == required_classes
    full_ids = {case["id"] for case in cases} if independent else set(canonical)
    backend_complete = bool(by_backend) and all(
        {row["case_id"] for row in rows if row["backend"] == name} == full_ids
        for name in by_backend
    )
    backend_gates = {
        name: {
            "recall_at_5_at_least_85_percent": metrics["recall_at_5"] is not None and metrics["recall_at_5"] >= .85,
            "zero_false_returns_on_negatives": metrics["false_returns_on_negatives"] == 0,
            "p95_under_150ms": metrics["p95_latency_ms"] < 150,
            "zero_stale_returns": metrics["stale_returns"] == 0,
            "zero_unauthorized_returns": metrics["unauthorized_returns"] == 0,
        }
        for name, metrics in by_backend.items()
    }
    gates = {"required_development_classes_present" if not independent else "required_independent_classes_present": complete_classes, "every_backend_has_complete_suite": backend_complete, "each_backend_passes_all_thresholds": bool(backend_gates) and all(all(values.values()) for values in backend_gates.values()), "recall_at_5_at_least_85_percent": overall["recall_at_5"] is not None and overall["recall_at_5"] >= .85, "zero_false_returns_on_negatives": overall["false_returns_on_negatives"] == 0, "p95_under_150ms": overall["p95_latency_ms"] < 150, "zero_stale_returns": overall["stale_returns"] == 0, "zero_unauthorized_returns": overall["unauthorized_returns"] == 0}
    return {"protocol_version": PROTOCOL_VERSION, "thresholds": dict(THRESHOLDS), "overall": overall, "by_class": by_class, "by_backend": by_backend, "backend_gates": backend_gates, "gates": gates, "accepted": all(gates.values())}


def evaluate(cases, rows) -> dict:
    """Development-only scoring; independent scoring uses the authorized path."""
    cases = list(cases)
    canonical = {case["id"]: case for case in DEVELOPMENT_CASES}
    if any(canonical.get(case.get("id")) != case for case in cases):
        raise ValueError("evaluate accepts only frozen development case identities")
    return _evaluate(cases, rows)


def fixture_identity(path: str | Path) -> str:
    """Hash a caller-owned development fixture without retaining its contents."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
