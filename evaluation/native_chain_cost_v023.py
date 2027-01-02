"""Optional public-fixture diagnostic for Native multi-hop query cost.

This is development-only evidence. It is not a blind evaluation, timing SLA,
parity gate, or release approval. Run from the checkout with
``python -m evaluation.native_chain_cost_v023``; ``--runtime-root`` can pin a
different imported package root without embedding its path in the report.
Exit 2 retains the measured report when a safety control fails or cannot run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from time import perf_counter

from evaluation import retrieval_development_v023 as development
from palimpsest import cognition, fused_relations, fused_structured, store
from palimpsest.domains.cognition import cog_token
from tests import retention_fixtures

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_IMPORTS = {
    "cognition": cognition,
    "fused_relations": fused_relations,
    "fused_structured": fused_structured,
    "store": store,
    "cog_token": cog_token,
}
SUPPORT_IMPORTS = {
    "development_runner": development,
    "fixture_writer": retention_fixtures,
}
ROUTES = ("first_relevant", "complete_set")
FIRST_BUDGET = {"max_ids": 1, "max_bytes": development.MAX_BYTES}


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _module_path(module) -> Path:
    path = getattr(module, "__file__", None)
    if not isinstance(path, str):
        raise RuntimeError("an imported evidence module has no physical source file")
    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise RuntimeError("an imported evidence module source file is unavailable")
    return resolved


def _runtime_tree_binding(runtime_root: Path) -> tuple[str, int]:
    package_root = _module_path(cognition).parent
    if package_root != runtime_root / "palimpsest":
        raise RuntimeError("runtime package root mismatch")
    entries = []
    for path in sorted(package_root.rglob("*.py")):
        resolved = path.resolve()
        if not resolved.is_relative_to(package_root):
            raise RuntimeError("runtime package contains an external source link")
        if resolved.is_file():
            entries.append(
                (resolved.relative_to(package_root).as_posix(), _file_sha256(resolved))
            )
    if not entries:
        raise RuntimeError("runtime package source inventory is empty")
    encoded = json.dumps(entries, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest(), len(entries)


def bindings(runtime_root: Path | str | None = None) -> dict:
    """Hash imported files; support hashes fingerprint them, not checkout origin."""
    root = (
        PROJECT_ROOT
        if runtime_root is None
        else Path(runtime_root).expanduser().resolve()
    )
    runtime_hashes = {}
    for name, module in RUNTIME_IMPORTS.items():
        path = _module_path(module)
        if not path.is_relative_to(root / "palimpsest"):
            raise RuntimeError(f"runtime import root mismatch for {name}")
        runtime_hashes[name] = _file_sha256(path)
    tree_hash, tree_file_count = _runtime_tree_binding(root)
    support_hashes = {
        name: _file_sha256(_module_path(module))
        for name, module in SUPPORT_IMPORTS.items()
    }
    fixture_path = Path(development.FIXTURE).resolve()
    if not fixture_path.is_file():
        raise RuntimeError("public development fixture is unavailable")
    return {
        "runtime_import_origin": "checkout"
        if root == PROJECT_ROOT
        else "external-root",
        "runtime_imports_sha256": runtime_hashes,
        "runtime_tree_sha256": tree_hash,
        "runtime_tree_file_count": tree_file_count,
        "support_imports_sha256": support_hashes,
        "runner_sha256": _file_sha256(Path(__file__).resolve()),
        "fixture_sha256": _file_sha256(fixture_path),
    }


def model_bindings() -> dict[str, str]:
    """Identify the configured offline model by file digest, never by path."""
    model_dir = Path(cog_token.default_model_dir()).resolve()
    required = ("model.onnx", "tokenizer.json")
    if any(not (model_dir / name).is_file() for name in required):
        raise RuntimeError("pinned offline encoder files are unavailable")
    actual = {name: _file_sha256(model_dir / name) for name in required}
    pinned = {
        "model.onnx": cog_token.MINILM_MODEL_SHA256,
        "tokenizer.json": cog_token.MINILM_TOKENIZER_SHA256,
    }
    if actual != pinned:
        raise RuntimeError("configured model files differ from imported encoder pins")
    return actual


def validate_case_coverage(expected_case_ids, observations) -> None:
    expected = Counter(expected_case_ids)
    observed = Counter(row.get("case_id") for row in observations)
    if (
        not expected
        or any(count != 1 for count in expected.values())
        or observed != expected
    ):
        raise ValueError("incomplete or duplicate case coverage")


def is_exact_chain(expected_labels, returned_labels) -> bool:
    expected = list(expected_labels)
    returned = list(returned_labels)
    return len(returned) == len(set(returned)) and returned == expected


def require_same_decision(cold, warm) -> None:
    if cold != warm:
        raise RuntimeError("cold/warm decisions changed")


def is_withheld(response) -> bool:
    return (
        isinstance(response, dict)
        and response.get("status") == "abstained"
        and response.get("results") == []
    )


def summarize(rows) -> dict:
    summary = {}
    for route in ROUTES:
        group = [row for row in rows if row["route"] == route]
        if not group:
            raise ValueError(f"no observations for {route}")
        summary[route] = {
            "query_count": len(group),
            "expected_record_count": sum(row["expected_record_count"] for row in group),
            "returned_record_count": sum(row["returned_record_count"] for row in group),
            "first_relevant_matches": sum(row["first_relevant_match"] for row in group),
            "complete_set_matches": sum(row["complete_set_match"] for row in group),
            "complete_order_matches": sum(row["complete_order_match"] for row in group),
            "cold_ms_sum": sum(row["cold_ms"] for row in group),
            "warm_ms_sum": sum(row["warm_ms"] for row in group),
            "cold_ms_mean": fmean(row["cold_ms"] for row in group),
            "warm_ms_mean": fmean(row["warm_ms"] for row in group),
        }
    return summary


def _invoke(source, route, query):
    if route == "first_relevant":
        return source.select(query, FIRST_BUDGET)
    if route == "complete_set":
        return source.fused_candidates(
            query,
            limit=development.LIMIT,
            lanes=development.LANES,
            abstain=True,
        )
    raise ValueError("unknown diagnostic route")


def _normalize(raw, route, key_map):
    if route == "first_relevant":
        if not isinstance(raw, dict) or not isinstance(raw.get("refs"), list):
            raise RuntimeError("malformed first-relevant Native selection")
        refs = raw["refs"]
        if len(refs) > FIRST_BUDGET["max_ids"]:
            raise RuntimeError("first-relevant selection exceeded its limit")
        status = "selected" if refs else "empty"
    else:
        if not isinstance(raw, dict) or raw.get("status") not in {
            "supported",
            "abstained",
            "unavailable",
        }:
            raise RuntimeError("malformed complete-set Native selection")
        status = raw["status"]
        refs = raw.get("results", [])
        if (
            not isinstance(refs, list)
            or len(refs) > development.LIMIT
            or (status == "supported") != bool(refs)
        ):
            raise RuntimeError("inconsistent complete-set Native selection")

    evidence = []
    for row in refs:
        ident = row.get("id") if isinstance(row, dict) else None
        if ident not in key_map:
            raise RuntimeError("Native selection refers outside the public fixture")
        if not isinstance(row.get("revision"), str) or not row["revision"]:
            raise RuntimeError("missing evidence revision")
        entry = {"label": key_map[ident], "revision": row["revision"]}
        if route == "complete_set":
            sources = row.get("candidate_sources")
            if (
                not isinstance(sources, (list, tuple))
                or not sources
                or not set(sources) <= set(development.LANES)
            ):
                raise RuntimeError("missing or unknown evidence lane")
            entry["candidate_sources"] = list(sources)
        evidence.append(entry)
    return {"status": status, "evidence": evidence}


def _measure_case(temp_root: Path, case: dict, corpus: list, route: str) -> dict:
    database = temp_root / f"{case['id']}-{route}.sqlite3"
    source, key_map = development.seed(database, corpus)
    decisions = []
    timings = []
    for _phase in ("cold", "warm"):
        start = perf_counter()
        raw = _invoke(source, route, case["query"])
        timings.append((perf_counter() - start) * 1000.0)
        decisions.append(_normalize(raw, route, key_map))
    require_same_decision(decisions[0], decisions[1])

    expected_labels = list(case["expected_ids"])
    returned_labels = [row["label"] for row in decisions[0]["evidence"]]
    first_match = bool(returned_labels and returned_labels[0] in expected_labels)
    set_match = Counter(expected_labels) == Counter(returned_labels)
    ordered_match = (
        route == "complete_set"
        and decisions[0]["status"] == "supported"
        and is_exact_chain(expected_labels, returned_labels)
    )
    return {
        "case_id": case["id"],
        "query": case["query"],
        "route": route,
        "status": decisions[0]["status"],
        "expected_labels": expected_labels,
        "returned_labels": returned_labels,
        "expected_record_count": len(expected_labels),
        "returned_record_count": len(returned_labels),
        "first_relevant_match": first_match,
        "complete_set_match": set_match,
        "complete_order_match": ordered_match,
        "cold_warm_identity": True,
        "cold_ms": timings[0],
        "warm_ms": timings[1],
    }


def _safety_source(temp_root: Path, stem: str, corpus: list):
    return development.seed(temp_root / f"{stem}.sqlite3", corpus)


def _broken_chain_control(
    temp_root: Path, case: dict, corpus: list, missing_label: str
) -> dict:
    remaining = [row for row in corpus if row["id"] != missing_label]
    source, _ = _safety_source(
        temp_root, f"broken-{case['id']}-{missing_label}", remaining
    )
    response = source.fused_candidates(
        case["query"], limit=development.LIMIT, lanes=development.LANES, abstain=True
    )
    return {
        "case_id": case["id"],
        "missing_label": missing_label,
        "withheld": is_withheld(response),
    }


def _withdrawal_control(
    temp_root: Path, case: dict, corpus: list, withdrawn_label: str
) -> dict:
    database = temp_root / f"withdrawn-{case['id']}.sqlite3"
    source, key_map = development.seed(database, corpus)
    withdrawn_id = next(
        ident for ident, label in key_map.items() if label == withdrawn_label
    )
    writer = store.Store(database, "replay", "desk")
    original_snapshot = source.snapshot_times
    triggered = False

    def withdraw_before_final_snapshot(ids, *args, **kwargs):
        nonlocal triggered
        if not triggered and withdrawn_id in ids:
            writer.forget(withdrawn_id)
            triggered = True
        return original_snapshot(ids, *args, **kwargs)

    source.snapshot_times = withdraw_before_final_snapshot
    response = source.fused_candidates(
        case["query"], limit=development.LIMIT, lanes=development.LANES, abstain=True
    )
    return {
        "case_id": case["id"],
        "withdrawn_label": withdrawn_label,
        "triggered": triggered,
        "withheld": triggered and is_withheld(response),
    }


def _verify_bindings_unchanged(before, model_before, runtime_root) -> None:
    if bindings(runtime_root) != before or model_bindings() != model_before:
        raise RuntimeError("diagnostic inputs changed during run")


def run(runtime_root: Path | str | None = None) -> dict:
    """Run the optional diagnostic on the pinned public development fixture."""
    data = development.load_suite()
    cases = [case for case in data["cases"] if case["class"] == "multi_hop"]
    if not cases:
        raise ValueError("public fixture has no multi-hop cases")
    before = bindings(runtime_root)
    model_before = model_bindings()
    expected_case_ids = [case["id"] for case in cases]
    rows = []

    with TemporaryDirectory(
        prefix="native-chain-cost-v023-", dir=os.environ.get("TMPDIR")
    ) as temporary:
        temp_root = Path(temporary)
        for case in cases:
            for route in ROUTES:
                rows.append(_measure_case(temp_root, case, data["corpus"], route))

        broken = []
        for case in cases:
            for label in case["expected_ids"]:
                try:
                    row = _broken_chain_control(temp_root, case, data["corpus"], label)
                except Exception:
                    row = {
                        "case_id": case["id"],
                        "missing_label": label,
                        "withheld": False,
                        "error": "control_unavailable",
                    }
                broken.append(row)

        withdrawn = []
        for case in cases:
            label = case["expected_ids"][len(case["expected_ids"]) // 2]
            try:
                row = _withdrawal_control(temp_root, case, data["corpus"], label)
            except Exception:
                row = {
                    "case_id": case["id"],
                    "withdrawn_label": label,
                    "triggered": False,
                    "withheld": False,
                    "error": "control_unavailable",
                }
            withdrawn.append(row)

    for route in ROUTES:
        validate_case_coverage(
            expected_case_ids, [row for row in rows if row["route"] == route]
        )
    _verify_bindings_unchanged(before, model_before, runtime_root)
    return {
        "evidence_class": "optional public development diagnostic",
        "not_evidence_for": [
            "blind evaluation",
            "timing SLA",
            "cross-runtime parity",
            "release approval",
        ],
        "bindings": before,
        "model_files_sha256": model_before,
        "query_count": len(cases),
        "routes": list(ROUTES),
        "timing_definition": {
            "cold": ("first call on a fresh seeded Native/SQLite fixture in the same process; "
                     "includes lazy initialization when needed, but later fixtures may reuse the ONNX session"),
            "warm": "immediate second call on the same Native/SQLite fixture",
            "limitations": "single local run, no OS-cache flush, no percentile or SLA inference",
        },
        "rows": rows,
        "aggregate": summarize(rows),
        "safety_controls": {
            "broken_chain_cases": len(broken),
            "broken_chain_withheld": sum(row["withheld"] for row in broken),
            "mid_query_withdrawal_cases": len(withdrawn),
            "mid_query_withdrawal_triggered": sum(
                row["triggered"] for row in withdrawn
            ),
            "mid_query_withdrawal_withheld": sum(row["withheld"] for row in withdrawn),
            "broken_chains": broken,
            "withdrawals": withdrawn,
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runtime-root",
        type=Path,
        default=PROJECT_ROOT,
        help="expected root for actual imported palimpsest modules (not included in output)",
    )
    args = parser.parse_args(argv)
    report = run(args.runtime_root)
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    controls = report["safety_controls"]
    if any(
        not row["withheld"]
        for key in ("broken_chains", "withdrawals")
        for row in controls[key]
    ):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
