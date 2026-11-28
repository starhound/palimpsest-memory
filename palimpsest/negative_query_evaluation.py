"""Offline, isolated unrelated-query precision gate (independent of control recall)."""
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
from .service import Service
from .store import Store

DEFAULT_CORPUS = Path(__file__).resolve().parent.parent / "evaluation" / "negative_queries_v1.json"
CATEGORIES = {"unrelated", "common_confusion", "shared_entity", "lexical_overlap"}
INTERFACES = ("store.search", "store.search_hybrid", "service.search", "service.search_hybrid")
PINNED_ENV = {
    "PALIMPSEST_EMBEDDING_ENABLED": "0",
    "PALIMPSEST_MEMORY_BACKEND": "deterministic",
    "PALIMPSEST_LANGFUSE_ENABLED": "0",
}


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def validate_corpus(corpus):
    """Reject malformed/empty fixtures rather than granting a vacuous pass."""
    if corpus.get("schema_version") != 1:
        raise ValueError("unsupported negative-query schema_version")
    for key in ("dataset_version", "threshold_version"):
        if not _nonempty(corpus.get(key)):
            raise ValueError(f"missing {key}")
    thresholds = corpus["thresholds"]
    for key in ("max_false_positive_rate", "min_control_recall"):
        value = thresholds[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"invalid {key}")
    config = corpus["retrieval"]
    if type(config["limit"]) is not int or not 1 <= config["limit"] <= 1000:
        raise ValueError("invalid retrieval limit")
    if type(config["prefetch"]) is not bool:
        raise ValueError("invalid prefetch")
    value = config["support_threshold"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError("invalid support_threshold")
    if not _nonempty(config["support_threshold_version"]):
        raise ValueError("invalid support_threshold_version")
    seen = set()
    for key in ("memories", "negative_queries", "positive_controls"):
        if not isinstance(corpus[key], list) or not corpus[key]:
            raise ValueError(f"empty {key}")
        for row in corpus[key]:
            if not _nonempty(row.get("id")) or row["id"] in seen:
                raise ValueError("missing or duplicate fixture id")
            seen.add(row["id"])
            if not _nonempty(row.get("content" if key == "memories" else "query")):
                raise ValueError(f"empty text in {key}")
    contents = [row["content"] for row in corpus["memories"]]
    if len(contents) != len(set(contents)):
        raise ValueError("duplicate memory content")
    for row in corpus["memories"]:
        if not isinstance(row["entities"], list) or not all(_nonempty(x) for x in row["entities"]):
            raise ValueError("invalid entities")
    if {row["category"] for row in corpus["negative_queries"]} != CATEGORIES:
        raise ValueError("negative queries must cover all four categories")
    for row in corpus["negative_queries"]:
        if row.get("expected_abstention") is not True or not _nonempty(row.get("rationale")):
            raise ValueError("negative cases must explicitly expect abstention with rationale")
    memory_ids = {row["id"] for row in corpus["memories"]}
    for row in corpus["positive_controls"]:
        expected = row["expected_memory_ids"]
        if not isinstance(expected, list) or not expected or not all(x in memory_ids for x in expected):
            raise ValueError("invalid positive control expected_memory_ids")
    return corpus


def _negative_metrics(rows, maximum):
    errors = sum("error" in row for row in rows)
    false_positives = sum(row.get("false_positive", False) for row in rows)
    rate = None if errors else false_positives / len(rows)
    return {"queries": len(rows), "errors": errors, "false_positives": false_positives,
            "false_positive_rate": rate, "passed": rate is not None and rate <= maximum}


def _blocked_network(*args, **kwargs):
    raise RuntimeError("network access forbidden in negative-query evaluation")


def run_negative_query_evaluation(corpus_path=DEFAULT_CORPUS, commit=None):
    path = Path(corpus_path)
    raw = path.read_bytes()
    corpus = validate_corpus(json.loads(raw))
    if commit is None:
        try:
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent.parent,
                text=True, stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            commit = "unknown"
    thresholds = corpus["thresholds"]
    config = corpus["retrieval"]
    environment = dict(PINNED_ENV, PALIMPSEST_SUPPORT_THRESHOLD=str(config["support_threshold"]),
                       PALIMPSEST_THRESHOLD_VERSION=config["support_threshold_version"])
    reports = {}
    # Only fresh temporary databases. No path/endpoint/identity from caller or environment.
    # Scoped environment restoration makes this callable from narrow unit tests as well.
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, environment))
        for target in ("socket.create_connection", "socket.socket.connect", "socket.socket.connect_ex"):
            stack.enter_context(patch(target, _blocked_network))
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="palimpsest-negative-query-"))
        for index, interface in enumerate(INTERFACES):
            store = Store(Path(directory) / f"fixture-{index}.sqlite3",
                          namespace="evaluation/negative-query-v1", workspace="negative-query-fixture",
                          freshness_policy={"version": "freshness-disabled-v1", "rules": []})
            service = Service(store, require_principal=True, tracer=SimpleNamespace(enabled=False))
            principal = Identity("negative-query-evaluator", "offline-fixture", "negative-query-fixture")
            by_content = {}
            for memory in corpus["memories"]:
                remembered = service.dispatch("remember", {
                    "content": memory["content"], "source": "evaluation:negative-query-v1:" + memory["id"],
                    "entities": memory["entities"], "visibility": "workspace", "t_valid": "2026-01-01T00:00:00Z",
                }, principal=principal)
                # Explicit synthetic source evidence; do not bypass legacy or
                # unknown provenance rejection in the retrieval implementation.
                store.provenance_repair(remembered['id'],
                    source_ref='evaluation:negative-query-v1:' + memory['id'])
                by_content[memory["content"]] = memory["id"]

            def retrieve(query):
                args = {"query": query, "limit": config["limit"], "prefetch": config["prefetch"]}
                if interface.startswith("service."):
                    return service.dispatch(interface.split(".")[1], args, principal=principal)["results"]
                return getattr(store, interface.split(".")[1])(**args, principal=principal)

            def observe(case):
                result = {"id": case["id"], "query": case["query"]}
                try:
                    hits = retrieve(case["query"])
                    result["returned_memory_ids"] = sorted({by_content[row["content"]] for row in hits})
                    result["hit_count"] = len(hits)
                except Exception as exc:
                    # An exception is unknown, never an empty result / successful abstention.
                    result["error"] = {"type": type(exc).__name__, "message": str(exc)}
                return result

            negatives = []
            for case in corpus["negative_queries"]:
                result = observe(case)
                result.update(category=case["category"], expected_abstention=True, rationale=case["rationale"])
                if "error" not in result:
                    result["false_positive"] = bool(result["hit_count"])
                negatives.append(result)
            controls = []
            for case in corpus["positive_controls"]:
                result = observe(case)
                result["expected_memory_ids"] = case["expected_memory_ids"]
                if "error" not in result:
                    result["recalled"] = set(case["expected_memory_ids"]) <= set(result["returned_memory_ids"])
                controls.append(result)
            negative_metrics = _negative_metrics(negatives, thresholds["max_false_positive_rate"])
            categories = {category: _negative_metrics(
                [row for row in negatives if row["category"] == category], thresholds["max_false_positive_rate"])
                for category in sorted(CATEGORIES)}
            control_errors = sum("error" in row for row in controls)
            recalled = sum(row.get("recalled", False) for row in controls)
            recall = None if control_errors else recalled / len(controls)
            control_metrics = {"queries": len(controls), "errors": control_errors, "recalled": recalled,
                               "control_recall": recall,
                               "passed": recall is not None and recall >= thresholds["min_control_recall"]}
            reports[interface] = {
                "negative_metrics": negative_metrics, "categories": categories,
                "control_metrics": control_metrics, "negative_results": negatives, "control_results": controls,
                "passed": negative_metrics["passed"] and control_metrics["passed"]
                          and all(value["passed"] for value in categories.values()),
            }
    return {
        "runner_version": "negative-query-runner-v1", "commit": commit,
        "dataset_version": corpus["dataset_version"], "dataset_sha256": hashlib.sha256(raw).hexdigest(),
        "threshold_version": corpus["threshold_version"], "thresholds": thresholds,
        "retrieval": config, "runtime": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version},
        "mode": "isolated-offline-deterministic", "interfaces": reports,
        "passed": all(value["passed"] for value in reports.values()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    args = parser.parse_args(argv)
    try:
        report = run_negative_query_evaluation(args.corpus)
    except Exception as exc:
        print(json.dumps({"passed": False, "error": {"type": type(exc).__name__, "message": str(exc)}}, sort_keys=True))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    has_errors = any(value["negative_metrics"]["errors"] or value["control_metrics"]["errors"]
                     for value in report["interfaces"].values())
    return 2 if has_errors else (0 if report["passed"] else 1)


if __name__ == "__main__":
    raise SystemExit(main())
