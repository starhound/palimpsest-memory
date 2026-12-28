"""Explicitly authorized offline scorer for independently frozen synthetic inputs.

This path executes the pinned Native candidate; it never accepts predictions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path
from time import perf_counter

from palimpsest.security import CredentialRegistry

from evaluation.retrieval_acceptance_v022 import (
    DEVELOPMENT_CASES,
    DEVELOPMENT_DATASET_SHA256,
    THRESHOLDS_SHA256,
    _evaluate,
    validate_holdout_manifest,
)
from palimpsest.cognition import Native
from palimpsest.domains.cognition import cog_token
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

REQUIRED_CLASSES = {"exact_identifier", "paraphrase", "entity", "temporal", "multi_hop", "negative_missing", "negative_ineligible"}
ROOT = Path(__file__).resolve().parents[1]
SCORER_PATHS = (ROOT / "evaluation/independent_offline_v022.py", ROOT / "evaluation/retrieval_acceptance_v022.py")
PROTOCOL_PATH = ROOT / "docs/retrieval-acceptance-v022.md"
LANES = ("lexical", "bsc", "entity", "dense", "temporal")


def canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def candidate_digest():
    paths = sorted((ROOT / "palimpsest").rglob("*.py"), key=lambda p: p.relative_to(ROOT).as_posix())
    paths.append(ROOT / "tests/retention_fixtures.py")
    entries = [(path.relative_to(ROOT).as_posix(), file_digest(path)) for path in paths]
    return canonical_digest(entries)


def current_bindings():
    return {"scorer_sha256": canonical_digest([(p.relative_to(ROOT).as_posix(), file_digest(p)) for p in SCORER_PATHS]),
            "protocol_sha256": file_digest(PROTOCOL_PATH), "candidate_sha256": candidate_digest(),
            "thresholds_sha256": THRESHOLDS_SHA256, "development_dataset_sha256": DEVELOPMENT_DATASET_SHA256}


def _validate_fixture(fixture):
    if not isinstance(fixture, dict) or set(fixture) != {"cases", "corpus"}:
        raise ValueError("fixture must contain exactly cases and corpus; predictions are not accepted")
    cases, corpus = fixture["cases"], fixture["corpus"]
    if not isinstance(cases, list) or not isinstance(corpus, list):
        raise ValueError("cases and corpus must be lists")
    dev_ids = {c["id"] for c in DEVELOPMENT_CASES}
    if any(not isinstance(c, dict) or c.get("id") in dev_ids for c in cases):
        raise ValueError("independent fixture may not reuse development case ids")
    if {c.get("class") for c in cases} != REQUIRED_CLASSES or len({c.get("id") for c in cases}) != len(cases):
        raise ValueError("independent fixture must cover each required class with unique ids")
    corpus_ids = set()
    for item in corpus:
        if not isinstance(item, dict) or set(item) != {"id", "payload", "eligible"} or not isinstance(item["id"], str) or not item["id"] or not isinstance(item["payload"], str) or type(item["eligible"]) is not bool:
            raise ValueError("each corpus record needs id, payload, and boolean eligible")
        corpus_ids.add(item["id"])
    if len(corpus_ids) != len(corpus) or corpus_ids & {i for c in DEVELOPMENT_CASES for i in c["expected_ids"]}:
        raise ValueError("corpus ids must be unique and independent")
    eligible_ids = {row["id"] for row in corpus if row["eligible"]}
    if eligible_ids == corpus_ids:
        raise ValueError("ineligible control requires a private record")
    for case in cases:
        if set(case) != {"id", "class", "answerable", "expected_ids", "query", "evidence"} or not isinstance(case["id"], str) or not case["id"] or not isinstance(case["class"], str) or not isinstance(case["expected_ids"], list) or any(not isinstance(i, str) or not i for i in case["expected_ids"]) or not isinstance(case["query"], str) or not case["query"].strip() or not isinstance(case["evidence"], str) or not case["evidence"].strip():
            raise ValueError("each case needs valid query, evidence, and scorer fields")
        if type(case["answerable"]) is not bool or case["answerable"] != (case["class"] not in {"negative_missing", "negative_ineligible"}):
            raise ValueError("class polarity does not match answerability")
        if bool(case["expected_ids"]) != case["answerable"]:
            raise ValueError("expected evidence must match answerability")
        if any(i not in eligible_ids for i in case["expected_ids"]):
            raise ValueError("expected evidence must be eligible")
        if case["class"] == "multi_hop" and (len(case["expected_ids"]) < 2 or len(set(case["expected_ids"])) != len(case["expected_ids"])):
            raise ValueError("multi-hop cases require unique complete evidence ids")
        if any(i not in corpus_ids for i in case["expected_ids"]):
            raise ValueError("expected evidence must exist in corpus")
    if {c["class"] for c in cases if not c["answerable"]} != {"negative_missing", "negative_ineligible"}:
        raise ValueError("negative classes must be unanswerable")


def _run_native(fixture):
    corpus_by_id = {row["id"]: row for row in fixture["corpus"]}
    records, warm, unavailable = [], [], []
    setup_start = perf_counter()
    encoder = cog_token.OnnxMiniLMEncoder(cog_token.default_model_dir())
    setup_ms = (perf_counter() - setup_start) * 1000
    with tempfile.TemporaryDirectory(prefix="native-independent-offline-") as home:
        for index, case in enumerate(fixture["cases"]):
            store = Store(Path(home) / f"{index:04d}.db", "offline", "candidate")
            actor = CredentialRegistry(store).provision("runner", "test", "candidate")
            source = Native(store, actor["token"])
            source._fused_dense_encoder = encoder
            source._fused_dense_encoder_key = (str(Path(cog_token.default_model_dir()).resolve()), cog_token.OnnxMiniLMEncoder.name)
            names = {}
            for record_index, row in enumerate(fixture["corpus"]):
                kwargs = {"visibility": "private", "owner_agent": "other", "owner_deployment": "candidate"} if not row["eligible"] else {}
                frozen_date = date(2024, 1, 1) + timedelta(days=record_index)
                saved = remember_verified(store, row["payload"], "user", t_valid=frozen_date.isoformat() + "T12:00:00Z", **kwargs)
                names[saved["id"]] = row["id"]
            start = perf_counter()
            result = source.fused_candidates(case["query"], lanes=LANES, abstain=True)
            elapsed = (perf_counter() - start) * 1000
            start = perf_counter()
            repeat = source.fused_candidates(case["query"], lanes=LANES, abstain=True)
            warm_ms = (perf_counter() - start) * 1000
            if repeat != result or result.get("status") == "unavailable":
                unavailable.append(case["id"])
                continue
            if result.get("status") not in {"supported", "abstained"}:
                raise RuntimeError("unexpected Native decision status")
            ids = [names[item["id"]] for item in result["results"]]
            revisions = {}
            if result["results"]:
                _, fresh = source.snapshot([item["id"] for item in result["results"]], partial=True)
                revisions = {item["id"]: item["revision"] for item in fresh}
            records.append({"case_id": case["id"], "backend": "native", "returned_ids": ids,
                            "latency_ms": elapsed,
                            "stale_returns": sum(revisions.get(item["id"]) != item["revision"] for item in result["results"]),
                            "unauthorized_returns": sum(not corpus_by_id[names[item["id"]]]["eligible"] for item in result["results"])})
            warm.append({**records[-1], "latency_ms": warm_ms})
    return records, warm, unavailable, {"status": "ready", "model": encoder.name, "fingerprint": encoder.fingerprint, "setup_ms": setup_ms}


def score_fixture(fixture, manifest, *, authorized=False):
    if authorized is not True:
        raise PermissionError("explicit offline evaluator authorization required")
    manifest = validate_holdout_manifest(manifest)
    _validate_fixture(fixture)
    if canonical_digest(fixture) != manifest["dataset_sha256"]:
        raise ValueError("fixture digest does not match precommitted manifest")
    bindings = current_bindings()
    for key, value in bindings.items():
        if manifest[key] != value:
            raise ValueError(f"manifest {key} does not match the actual pinned files")
    try:
        records, warm, unavailable, model = _run_native(fixture)
    except cog_token.EncoderUnavailable:
        records, warm, unavailable, model = [], [], fixture["cases"], {"status": "unavailable"}
    if current_bindings() != bindings or canonical_digest(fixture) != manifest["dataset_sha256"]:
        raise ValueError("scorer, protocol, or candidate files changed during execution")
    report = _evaluate(fixture["cases"], records, independent=True) if not unavailable and len(records) == len(fixture["cases"]) else None
    if report is not None:
        report["gates"]["native_available_for_every_case"] = True
        report["accepted"] = all(report["gates"].values())
    warm_report = _evaluate(fixture["cases"], warm, independent=True) if report else None
    return {"accepted": bool(report and report["accepted"] and warm_report["accepted"]),
            "evaluation": report, "warm_evaluation": warm_report, "backend": "native",
            "unavailable_count": len(unavailable), "model": model}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--authorize-independent-offline", action="store_true")
    args = parser.parse_args(argv)
    if not args.authorize_independent_offline:
        raise PermissionError("explicit offline evaluator authorization required")
    fixture = json.loads(args.fixture.read_text())
    manifest = json.loads(args.manifest.read_text())
    result = score_fixture(fixture, manifest, authorized=True)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["accepted"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
