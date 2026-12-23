"""Bounded synthetic support calibration over real isolated Store/Service paths.

No production policy changes, model calls, conversational imports or benefit score.
Intended for a single-threaded offline process (environment/network hooks are scoped).
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from .identity import Identity
from .negative_query_evaluation import (
    INTERFACES, PINNED_ENV, _blocked_network, run_negative_query_evaluation,
)
from .retrieval import QUERY_SUPPORT_VERSION
from .service import Service
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORPUS = ROOT / "evaluation" / "support_calibration_v1.json"
RUNNER_VERSION = "support-calibration-v1"
METRIC_DEFINITIONS = {
    "supported_recall": "Positive queries returning every expected fixture ID / all positive queries; extras do not increase recall.",
    "unsupported_retrieval": "Queries returning any ID outside their expected set / all queries, including positive queries with extra hits.",
    "negative_false_positive_rate": "Negative queries returning any memory / all negative queries.",
    "abstention": "Queries returning no memories / all queries; not equivalent to correct abstention.",
    "positive_abstention": "Positive queries returning no memories / all positive queries.",
    "negative_abstention": "Negative queries returning no memories / all negative queries.",
    "errors": "Any execution error makes every rate in that group unknown; numerators retain only observed successes, denominators retain eligible queries.",
}
BASE_THRESHOLD = 0.5
QUERY_TYPES = {"direct", "alias", "relationship", "unsupported_predicate",
               "unsupported_modifier", "paraphrase", "no_signal", "eligibility"}
RESULT_TYPE = "general_fact"


def _fields(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError("invalid fixture fields")


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise ValueError("invalid fixture text")


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("invalid threshold or support score")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError("nonfinite JSON number")


def load_corpus(path):
    path = Path(os.path.abspath(path))
    if path.suffix != ".json" or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("explicit non-symlink JSON fixture required")
    with path.open("rb") as stream:
        raw = stream.read(262145)
    if len(raw) > 262144:
        raise ValueError("fixture exceeds size bound")
    corpus = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
    validate_corpus(corpus)
    return corpus, raw


def validate_corpus(corpus):
    _fields(corpus, {"schema_version", "corpus_version", "provenance", "profiles", "memories", "queries"})
    if corpus["schema_version"] != RUNNER_VERSION or corpus["provenance"] != "synthetic":
        raise ValueError("only versioned synthetic contract fixtures are supported")
    _text(corpus["corpus_version"])
    for key, maximum in (("profiles", 8), ("memories", 64), ("queries", 64)):
        if not isinstance(corpus[key], list) or not 1 <= len(corpus[key]) <= maximum:
            raise ValueError("invalid fixture population")
    seen = set()
    for row in corpus["memories"]:
        _fields(row, {"id", "content", "entities", "support_score", "provenance_complete", "visibility"})
        _text(row["id"])
        _text(row["content"])
        if row["id"] in seen:
            raise ValueError("duplicate memory id")
        seen.add(row["id"])
        _number(row["support_score"])
        if type(row["provenance_complete"]) is not bool or row["visibility"] not in {"workspace", "private"}:
            raise ValueError("invalid eligibility fixture")
        if not isinstance(row["entities"], list) or len(row["entities"]) > 8:
            raise ValueError("invalid fixture entities")
        for entity in row["entities"]:
            _text(entity)
    if len({m["content"] for m in corpus["memories"]}) != len(seen):
        raise ValueError("duplicate content")
    query_ids = set()
    for row in corpus["queries"]:
        _fields(row, {"id", "query", "query_type", "result_type", "expected_memory_ids", "rationale"})
        for key in ("id", "query", "rationale"):
            _text(row[key])
        if row["id"] in query_ids:
            raise ValueError("duplicate query id")
        query_ids.add(row["id"])
        if row["query_type"] not in QUERY_TYPES or row["result_type"] != RESULT_TYPE:
            raise ValueError("unsupported query/result scope")
        ids = row["expected_memory_ids"]
        if not isinstance(ids, list) or not all(isinstance(x, str) and x in seen for x in ids) or len(set(ids)) != len(ids):
            raise ValueError("invalid relevance labels")
    if not any(q["expected_memory_ids"] for q in corpus["queries"]) or not any(not q["expected_memory_ids"] for q in corpus["queries"]):
        raise ValueError("positive and negative cases required")
    profile_ids = set()
    for profile in corpus["profiles"]:
        _fields(profile, {"id", "overrides", "rationale"})
        _text(profile["id"])
        _text(profile["rationale"])
        if profile["id"] in profile_ids:
            raise ValueError("duplicate profile")
        profile_ids.add(profile["id"])
        if not isinstance(profile["overrides"], list) or len(profile["overrides"]) > len(QUERY_TYPES):
            raise ValueError("invalid overrides")
        scopes = set()
        for override in profile["overrides"]:
            _fields(override, {"query_type", "result_type", "support_threshold"})
            scope = (override["query_type"], override["result_type"])
            if scope in scopes or scope[0] not in QUERY_TYPES or scope[1] != RESULT_TYPE:
                raise ValueError("duplicate or invalid override scope")
            scopes.add(scope)
            _number(override["support_threshold"])
    baselines = [p for p in corpus["profiles"] if p["id"] == "baseline"]
    if len(baselines) != 1 or baselines[0]["overrides"]:
        raise ValueError("unchanged baseline required")
    return corpus


def effective_threshold(profile, query):
    for override in profile["overrides"]:
        if (override["query_type"], override["result_type"]) == (query["query_type"], query["result_type"]):
            return override["support_threshold"]
    return BASE_THRESHOLD


def _rate(numerator, denominator, errors):
    return {"numerator": numerator, "denominator": denominator,
            "value": None if errors or not denominator else numerator / denominator}


def summarize(rows):
    """Query-level accounting, separately from returned-row precision or benefits."""
    errors = sum("error" in row for row in rows)
    positives = [r for r in rows if r["expected_memory_ids"]]
    negatives = [r for r in rows if not r["expected_memory_ids"]]
    return {
        "queries": len(rows), "errors": errors,
        "supported_recall": _rate(sum(r.get("recalled", False) for r in positives), len(positives), errors),
        "unsupported_retrieval": _rate(sum(r.get("unsupported_retrieval", False) for r in rows), len(rows), errors),
        "negative_false_positive_rate": _rate(sum(r.get("unsupported_retrieval", False) for r in negatives), len(negatives), errors),
        "abstention": _rate(sum(r.get("abstained", False) for r in rows), len(rows), errors),
        "positive_abstention": _rate(sum(r.get("abstained", False) for r in positives), len(positives), errors),
        "negative_abstention": _rate(sum(r.get("abstained", False) for r in negatives), len(negatives), errors),
    }


def _observe(store, service, principal, interface, case, profile, by_id):
    store.support_threshold = effective_threshold(profile, case)
    row = {**case, "effective_support_threshold": store.support_threshold}
    args = {"query": case["query"], "limit": 8, "prefetch": False, "as_of": "2026-07-01T00:00:00Z"}
    try:
        if interface.startswith("service."):
            envelope = service.dispatch(interface.split(".")[1], args, principal=principal)
            hits = envelope["results"]
            row["retrieval_status"] = envelope["retrieval_status"]
            row["abstention_reason"] = envelope["abstention_reason"]
        else:
            hits = getattr(store, interface.split(".")[1])(**args, principal=principal)
        returned = {by_id[hit["id"]] for hit in hits}
        expected = set(case["expected_memory_ids"])
        row.update(returned_memory_ids=sorted(returned), hit_count=len(hits),
                   recalled=bool(expected) and expected <= returned,
                   unsupported_retrieval=bool(returned - expected), abstained=not hits)
        row["evidence"] = sorted([{
            "id": by_id[h["id"]], "retrieval_path": h.get("retrieval_path", "unannotated"),
            "query_support_version": h["query_support_version"],
            "query_supported_clauses": h["query_supported_clauses"],
            "query_support_evidence_ids": sorted(by_id[i] for i in h["query_support_evidence_ids"]),
        } for h in hits], key=lambda h: h["id"])
    except Exception as exc:
        # Unknown must not become a successful abstention. Do not leak input/error text.
        row["error"] = {"type": type(exc).__name__}
        for key in ("recalled", "unsupported_retrieval", "abstained", "returned_memory_ids", "hit_count", "evidence"):
            row.pop(key, None)
    return row


def run_calibration(corpus_path=DEFAULT_CORPUS):
    corpus, raw = load_corpus(corpus_path)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT))
    profiles = {}
    environment = dict(PINNED_ENV, PALIMPSEST_SUPPORT_THRESHOLD="0.5", PALIMPSEST_THRESHOLD_VERSION="support-v1")
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, environment))
        for target in ("socket.create_connection", "socket.socket.connect", "socket.socket.connect_ex"):
            stack.enter_context(patch(target, _blocked_network))
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="palimpsest-calibration-")))
        for pi, profile in enumerate(corpus["profiles"]):
            interfaces = {}
            for ii, interface in enumerate(INTERFACES):
                store = Store(directory / f"{pi}-{ii}.sqlite3", namespace="evaluation/support-calibration-v1",
                              workspace="support-calibration-fixture",
                              freshness_policy={"version": "disabled-calibration-v1", "rules": []})
                service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
                principal = Identity("calibration-evaluator", "offline", "support-calibration-fixture")
                by_id = {}
                for memory in corpus["memories"]:
                    # Scores/eligibility are explicit synthetic inputs, not model measurements.
                    seeded = service.dispatch("remember", {
                        "content": memory["content"], "entities": memory["entities"],
                        "source": "evaluation:support-calibration-v1:" + memory["id"],
                        "visibility": memory["visibility"], "t_valid": "2026-01-01T00:00:00Z",
                    }, principal=principal)
                    ident = seeded["id"]
                    by_id[ident] = memory["id"]
                    if memory["provenance_complete"]:
                        # Explicit synthetic confirmation through the real repair path;
                        # rows authored as incomplete stay legacy and ineligible.
                        repaired = service.dispatch("provenance_repair", {
                            "id": ident, "user_confirmed": True,
                            "source_ref": "evaluation:support-calibration-v1:" + memory["id"],
                            "source_version": corpus["corpus_version"],
                        }, principal=principal)
                        if not repaired["repair_applied"] or repaired["classification"] != "verified":
                            raise RuntimeError("synthetic provenance confirmation failed: " + memory["id"])
                    with store._connection(write=True) as db:
                        db.execute("UPDATE memories SET support_score=?, provenance_complete=?, owner_agent=? WHERE id=?",
                                   (memory["support_score"], int(memory["provenance_complete"]),
                                    "other-agent" if memory["visibility"] == "private" else principal.agent, ident))
                rows = [_observe(store, service, principal, interface, case, profile, by_id)
                        for case in corpus["queries"]]
                interfaces[interface] = {"metrics": summarize(rows), "by_query_result_type": {
                    qt + "/" + RESULT_TYPE: summarize([r for r in rows if r["query_type"] == qt])
                    for qt in sorted({r["query_type"] for r in rows})}, "observations": rows}
            profiles[profile["id"]] = {"policy": profile, "interfaces": interfaces}
    # Original corpus/settings/zero-FPR gate, never relabeled or pooled with calibration.
    gate = run_negative_query_evaluation()
    errors = any(i["metrics"]["errors"] for p in profiles.values() for i in p["interfaces"].values())
    return {
        "schema_version": RUNNER_VERSION, "runner_version": RUNNER_VERSION,
        "commit": commit, "working_tree_dirty": dirty,
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "retrieval_source_sha256": {Path(name).name: hashlib.sha256((ROOT / "palimpsest" / name).read_bytes()).hexdigest()
                                    for name in ("store.py", "domains/operations/service.py", "retrieval.py", "negative_query_evaluation.py")},
        "corpus_version": corpus["corpus_version"], "corpus_sha256": hashlib.sha256(raw).hexdigest(),
        "metric_definitions": METRIC_DEFINITIONS,
        "runtime": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "mode": "isolated-offline-deterministic-synthetic-contract",
        "policy": {"base_support_threshold": BASE_THRESHOLD, "support_version": "support-v1",
                   "query_support_version": QUERY_SUPPORT_VERSION, "limit": 8, "prefetch": False,
                   "as_of": "2026-07-01T00:00:00Z", "defaults_changed": False},
        "profiles": profiles, "negative_gate": gate,
        "negative_gate_scope": "Unchanged baseline 0.5 only; not certification of experimental scopes or a substitute for their review.",
        "limitations": ["Synthetic authored scores and relevance labels, not calibrated probabilities or human outcomes.",
                        "No conversational benefit, semantic entailment, production-scale recall or release certification is measured."],
        "execution_status": "error" if errors else "measured",
        "task_correctness": None, "user_usefulness": None,
        "decision": "retain defaults; synthetic boundary probes do not justify a production threshold change",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    args = parser.parse_args(argv)
    try:
        report = run_calibration(args.corpus)
    except Exception:
        print(json.dumps({"execution_status": "error", "error": "calibration failed; no measurements available"}))
        return 2
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    gate_errors = any(i["negative_metrics"]["errors"] or i["control_metrics"]["errors"]
                      for i in report["negative_gate"]["interfaces"].values())
    if report["execution_status"] == "error" or gate_errors:
        return 2
    return 0 if report["negative_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
