"""Frozen synthetic development benchmark for opt-in ingestion-topic hints.

This is not a qualification set.  It writes only synthetic rows to a private,
temporary SQLite database and never calls a retrieval/query operation.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import math
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from palimpsest.domains.cognition.ingestion_topics import (
    IngestionTopicProposal,
    derive_ingestion_topics,
    revalidate_ingestion_proposal,
)
from palimpsest.domains.operations.service import Service
from palimpsest.store import Store

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "evaluation" / "ingestion_topics_v023.json"
FIXTURE_SHA256 = "cea394886670ef036615a3158f1fe70b0ea559b6003ec61acf268db97a617c1c"
MEASURED_SOURCES = (
    "contracts/operations.py",
    "palimpsest/domains/cognition/ingestion_topics.py",
    "palimpsest/domains/operations/service.py",
    "palimpsest/domains/retrieval/temporal.py",
    "palimpsest/domains/retrieval/freshness.py",
    "palimpsest/domains/storage/security.py",
    "palimpsest/redaction.py",
    "palimpsest/store.py",
    "evaluation/ingestion_topics_v023.py",
)
EXPECTED_CASE_IDS = (
    "cedar-telemetry-supported",
    "harbor-cross-project-comention",
    "ambiguous-two-projects",
    "near-name-luna-lunarix",
    "unsupported-short-control",
    "projectless-topic-control",
    "unsupported-no-project-control",
)


@dataclass(frozen=True)
class FrozenFixture:
    sha256: str
    cases: tuple[dict[str, Any], ...]

    @property
    def case_ids(self) -> tuple[str, ...]:
        return tuple(case["id"] for case in self.cases)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_fixture(path: Path = FIXTURE_PATH) -> FrozenFixture:
    """Read and validate the exact pre-scoring synthetic fixture bytes."""
    raw = Path(path).read_bytes()
    digest = _sha256(raw)
    if digest != FIXTURE_SHA256:
        raise ValueError(
            f"fixture digest mismatch: expected {FIXTURE_SHA256}, got {digest}"
        )
    document = json.loads(raw)
    if (
        not isinstance(document, dict)
        or document.get("benchmark_id") != "ingestion-topics-v023-public-development"
        or document.get("kind") != "synthetic_public_development"
        or document.get("scoring_contract") != "exact-case-id-v1"
        or not isinstance(document.get("cases"), list)
    ):
        raise ValueError("fixture envelope is invalid")
    cases = document["cases"]
    ids = tuple(case.get("id") for case in cases if isinstance(case, dict))
    if len(ids) != len(cases) or ids != EXPECTED_CASE_IDS:
        raise ValueError(
            "fixture case IDs or ordering do not match the frozen manifest"
        )
    for case in cases:
        expected = case.get("expected")
        if (
            not isinstance(case.get("content"), str)
            or not isinstance(expected, dict)
            or expected.get("decision") not in {"supported", "abstain"}
            or not isinstance(expected.get("topics"), list)
            or not isinstance(expected.get("entities"), list)
        ):
            raise ValueError(f"invalid case payload for {case['id']}")
    return FrozenFixture(digest, tuple(cases))


def source_digests(root: Path = ROOT) -> dict[str, str]:
    """Bind actual measured bytes, without requiring a local-only Git tree."""
    return {
        relative: _sha256((root / relative).read_bytes())
        for relative in MEASURED_SOURCES
    }


def verify_runtime_imports(root: Path = ROOT) -> dict[str, str]:
    """Refuse to score if the interpreter imported another checkout or install."""
    expected = {
        "derive_ingestion_topics": root
        / "palimpsest/domains/cognition/ingestion_topics.py",
        "Service": root / "palimpsest/domains/operations/service.py",
        "Store": root / "palimpsest/store.py",
    }
    observed = {}
    for name, path in (
        ("Service", Service),
        ("Store", Store),
        ("derive_ingestion_topics", derive_ingestion_topics),
    ):
        source = inspect.getsourcefile(path)
        if source is None:
            raise ValueError(f"runtime source is unavailable for {name}")
        resolved = Path(source).resolve()
        if resolved != expected[name].resolve():
            raise ValueError(f"runtime import does not match frozen checkout: {name}")
        observed[name] = str(resolved)
    return observed


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


def _label_scores(
    cases: tuple[dict[str, Any], ...], predictions: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    topic_tp = topic_fp = topic_fn = 0
    project_tp = project_fp = project_fn = 0
    supported_total = supported_covered = 0
    predicted_supported = false_supported = correct_abstentions = missed_supported = 0

    for case in cases:
        ident = case["id"]
        expected = case["expected"]
        predicted = predictions[ident]
        expected_topics = {str(value).casefold() for value in expected["topics"]}
        predicted_topics = {str(value).casefold() for value in predicted["topics"]}
        topic_tp += len(expected_topics & predicted_topics)
        topic_fp += len(predicted_topics - expected_topics)
        topic_fn += len(expected_topics - predicted_topics)

        expected_project = expected.get("project")
        predicted_project = predicted.get("project")
        expected_project_key = expected_project.casefold() if expected_project else None
        predicted_project_key = (
            predicted_project.casefold() if predicted_project else None
        )
        if expected_project_key and expected_project_key == predicted_project_key:
            project_tp += 1
        elif predicted_project_key:
            project_fp += 1
            if expected_project_key:
                project_fn += 1
        elif expected_project_key:
            project_fn += 1

        expected_supported = expected["decision"] == "supported"
        is_predicted_supported = bool(predicted_topics or predicted_project_key)
        if expected_supported:
            supported_total += 1
            supported_covered += int(is_predicted_supported)
        if is_predicted_supported:
            predicted_supported += 1
            false_supported += int(not expected_supported)
        elif expected_supported:
            missed_supported += 1
        else:
            correct_abstentions += 1

    return {
        "decision": {
            "expected_supported_cases": supported_total,
            "predicted_supported_cases": predicted_supported,
            "supported_case_coverage": _ratio(supported_covered, supported_total),
            "false_supported_cases": false_supported,
            "missed_supported_cases": missed_supported,
            "correct_abstentions": correct_abstentions,
            "abstention_precision": _ratio(
                correct_abstentions, correct_abstentions + missed_supported
            ),
        },
        "topics": {
            "tp": topic_tp,
            "fp": topic_fp,
            "fn": topic_fn,
            "precision": _ratio(topic_tp, topic_tp + topic_fp),
            "recall": _ratio(topic_tp, topic_tp + topic_fn),
        },
        "projects": {
            "tp": project_tp,
            "fp": project_fp,
            "fn": project_fn,
            "precision": _ratio(project_tp, project_tp + project_fp),
            "recall": _ratio(project_tp, project_tp + project_fn),
            "misattributions": project_fp,
        },
    }


def _entity_scores(
    cases: tuple[dict[str, Any], ...], entity_rows: dict[str, list[str]]
) -> dict[str, Any]:
    tp = fp = fn = covered_cases = positive_cases = 0
    for case in cases:
        expected = {value.casefold() for value in case["expected"]["entities"]}
        actual = {value.casefold() for value in entity_rows[case["id"]]}
        tp += len(expected & actual)
        fp += len(actual - expected)
        fn += len(expected - actual)
        if expected:
            positive_cases += 1
            covered_cases += int(bool(expected & actual))
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": _ratio(tp, tp + fp),
        "recall": _ratio(tp, tp + fn),
        "expected_entity_case_coverage": _ratio(covered_cases, positive_cases),
    }


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(percentile * len(ordered)) - 1)
    return round(ordered[index], 3)


def _cost_summary(costs: dict[str, float]) -> dict[str, Any]:
    values = list(costs.values())
    return {
        "unit": "milliseconds per Service.dispatch_with_ingestion_topics call",
        "count": len(values),
        "mean": round(sum(values) / len(values), 3) if values else None,
        "median": round(statistics.median(values), 3) if values else None,
        "p95_nearest_rank": _percentile(values, 0.95),
        "max": round(max(values), 3) if values else None,
        "setup_and_fixture_load_included": False,
    }


def run_benchmark(fixture_path: Path = FIXTURE_PATH) -> dict[str, Any]:
    """Run one un-tuned pass against actual opt-in SQLite dispatch."""
    source_hashes = source_digests(ROOT)
    runtime_imports = verify_runtime_imports(ROOT)
    fixture = load_fixture(fixture_path)
    expected_by_id = {case["id"]: case["expected"] for case in fixture.cases}
    predictions: dict[str, dict[str, Any]] = {}
    ordinary_entities: dict[str, list[str]] = {}
    raw_cases: dict[str, dict[str, Any]] = {}
    costs: dict[str, float] = {}
    relationship_types: dict[str, int] = {}
    cross_project_comentions = 0
    other_relation_count = 0
    dispatch_calls = 0

    calls: dict[str, int] = {}
    observed_records: set[str] = set()
    recall_attempts = 0

    def reject_recall(*args, **kwargs):
        nonlocal recall_attempts
        recall_attempts += 1
        raise ValueError("unexpected recall during ingestion")

    with tempfile.TemporaryDirectory(prefix="ingestion-topics-v023-") as temporary:
        store = Store(
            Path(temporary) / "synthetic.sqlite3", "synthetic-v023", "public-dev"
        )
        store.search = store.search_hybrid = reject_recall
        service = Service(store)
        for case in fixture.cases:
            ident = case["id"]
            started = time.perf_counter_ns()
            accepted, proposal = service.dispatch_with_ingestion_topics(
                "remember",
                {
                    "content": case["content"],
                    "source": f"synthetic:{ident}",
                    "request_id": f"ingestion-topics-v023:{ident}",
                },
            )
            elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
            dispatch_calls += 1
            calls[ident] = calls.get(ident, 0) + 1
            if recall_attempts:
                raise ValueError("unexpected recall during ingestion")
            if (
                not isinstance(proposal, IngestionTopicProposal)
                or proposal.status not in {"pending", "abstained"}
                or proposal.record_id != accepted.get("id")
                or proposal.record_id in observed_records
                or proposal.source != f"synthetic:{ident}"
                or proposal.source != accepted.get("source")
                or accepted.get("content") != case["content"]
                or type(proposal.revision) is not int
                or proposal.revision != 1
                or proposal.recallable is not False
                or not proposal.uncertainty
                or proposal.namespace != store.namespace
                or proposal.workspace != store.workspace
                or (
                    proposal.status == "pending"
                    and not revalidate_ingestion_proposal(store, proposal)
                )
                or (
                    proposal.status == "abstained"
                    and (
                        proposal.project
                        or proposal.topics
                        or proposal.relationships
                        or not proposal.abstention_reason
                        or derive_ingestion_topics(store, accepted, enabled=True)
                        != proposal
                    )
                )
            ):
                raise ValueError(f"missing or invalid proposal for {ident}")
            observed_records.add(proposal.record_id)
            costs[ident] = round(elapsed_ms, 3)
            ordinary_entities[ident] = list(accepted.get("entities", []))
            predicted_project = proposal.project
            predicted_topics = list(proposal.topics)
            status = proposal.status
            predictions[ident] = {
                "project": predicted_project,
                "topics": predicted_topics,
            }
            relationships = []
            owner_map = {
                name.casefold(): owner.casefold()
                for name, owner in case.get("entity_project_owners", {}).items()
            }
            for relation in proposal.relationships:
                relation_type = relation.relation
                relationship_types[relation_type] = (
                    relationship_types.get(relation_type, 0) + 1
                )
                if relation_type != "co-mentioned":
                    other_relation_count += 1
                left_owner = owner_map.get(relation.left.casefold())
                right_owner = owner_map.get(relation.right.casefold())
                cross_project_comentions += int(
                    left_owner is not None
                    and right_owner is not None
                    and left_owner != right_owner
                )
                relationships.append(
                    {
                        "left": relation.left,
                        "right": relation.right,
                        "relation": relation_type,
                        "uncertainty": relation.uncertainty,
                    }
                )
            raw_cases[ident] = {
                "expected_decision": expected_by_id[ident]["decision"],
                "expected_project": expected_by_id[ident].get("project"),
                "expected_topics": list(expected_by_id[ident]["topics"]),
                "proposal_status": status,
                "predicted_project": predicted_project,
                "predicted_topics": predicted_topics,
                "ordinary_extracted_entities": ordinary_entities[ident],
                "relationships": relationships,
                "latency_ms": costs[ident],
            }

    if recall_attempts or calls != dict.fromkeys(fixture.case_ids, 1):
        raise ValueError("recall or case inventory changed during ingestion")
    candidate_scores = _label_scores(fixture.cases, predictions)
    no_labels = {case["id"]: {"project": None, "topics": []} for case in fixture.cases}
    oracle_labels = {
        case["id"]: {
            "project": case["expected"].get("project"),
            "topics": list(case["expected"]["topics"]),
        }
        for case in fixture.cases
    }
    entity_as_topic_labels = {
        ident: {"project": None, "topics": values}
        for ident, values in ordinary_entities.items()
    }
    baseline_scores = {
        "no_supplied_tags": _label_scores(fixture.cases, no_labels),
        "ordinary_extracted_entities_as_topic_labels": _label_scores(
            fixture.cases, entity_as_topic_labels
        ),
        "ordinary_extracted_entity_inventory": _entity_scores(
            fixture.cases, ordinary_entities
        ),
        "synthetic_oracle_supplied_tags": {
            "kind": "evaluation-only oracle; not a real tag API",
            "note": "Fixture labels are copied into this comparison only; they are not passed to Service or Store.",
            **_label_scores(fixture.cases, oracle_labels),
        },
    }

    project_misattributions = candidate_scores["projects"]["misattributions"]
    expected_topic_count = sum(
        len(case["expected"]["topics"]) for case in fixture.cases
    )
    predicted_topic_count = sum(len(item["topics"]) for item in predictions.values())
    verified_source = source_digests(ROOT)
    if (
        source_hashes != verified_source
        or runtime_imports != verify_runtime_imports(ROOT)
        or load_fixture(fixture_path).sha256 != fixture.sha256
    ):
        raise ValueError("source or fixture changed during benchmark run")

    class_counts = {
        "supported": sum(
            case["expected"]["decision"] == "supported" for case in fixture.cases
        ),
        "unsupported_or_ambiguous": sum(
            case["expected"]["decision"] == "abstain" for case in fixture.cases
        ),
        "ambiguous": sum(
            case["id"] == "ambiguous-two-projects" for case in fixture.cases
        ),
        "near_name": sum(
            case["id"] == "near-name-luna-lunarix" for case in fixture.cases
        ),
        "unsupported_controls": sum(
            case["id"].startswith("unsupported-") for case in fixture.cases
        ),
    }
    return {
        "benchmark_id": "ingestion-topics-v023-public-development",
        "qualification": False,
        "fixture": {
            "kind": "synthetic_public_development",
            "sha256": fixture.sha256,
            "case_count": len(fixture.cases),
            "case_ids": list(fixture.case_ids),
            "class_counts": class_counts,
        },
        "source": {
            "sha256": verified_source,
            "runtime_imports": runtime_imports,
        },
        "execution": {
            "backend": "SQLite Store",
            "entrypoint": "Service.dispatch_with_ingestion_topics('remember', ...)",
            "dispatch_calls": dispatch_calls,
            "recall_queries": recall_attempts,
            "python": sys.version.split()[0],
        },
        "counts": {
            "case_count": len(fixture.cases),
            "case_id_counts": calls,
            "expected_topic_labels": expected_topic_count,
            "predicted_topic_labels": predicted_topic_count,
        },
        "candidate": {
            **candidate_scores,
            "project_misattributions": project_misattributions,
            "co_mention_count": relationship_types.get("co-mentioned", 0),
            "co_mention_types": relationship_types,
            "cross_project_comentions": cross_project_comentions,
            "mistaken_cross_project_links": None,
            "cross_project_interpretation": "Risk count only: these are co-mentioned pairs with distinct synthetic project owners, not verified relations.",
            "verified_relation_count": 0 if not other_relation_count else None,
            "other_relation_count": other_relation_count,
            "ordinary_entity_baseline": baseline_scores[
                "ordinary_extracted_entity_inventory"
            ],
        },
        "baselines": baseline_scores,
        "cases_by_id": raw_cases,
        "per_record_cost_ms": costs,
        "cost_summary_ms": _cost_summary(costs),
        "limits": [
            "Labels and controls are synthetic development oracle data, not real user tags or a production tag API.",
            "A lexical topic proposal is not semantic validation, a project relationship, or a verified graph edge.",
            "Co-mention counts do not establish a relationship; this benchmark has no verified-relation oracle.",
            "Seven records do not establish generalization, real ingestion quality, retrieval utility, or qualification readiness.",
            "Timing is local in-process SQLite dispatch cost; it excludes process startup, fixture loading, and any later review or retrieval.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compact", action="store_true", help="emit compact JSON")
    args = parser.parse_args()
    report = run_benchmark()
    print(json.dumps(report, indent=None if args.compact else 2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
