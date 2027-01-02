"""Benchmark-only lane ablation over the frozen public v0.23 fixture.

This diagnostic measures Native candidate supply and the later admission path
separately. It is development evidence only; it does not enable a recall lane
or produce an independent scoring result.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from evaluation import independent_offline_v022 as provenance
from evaluation import retrieval_development_v023 as development
from palimpsest import cognition, fused_structured
from palimpsest.domains.cognition import cog_token

LANES = development.LANES
LIMIT = development.LIMIT
MAX_BYTES = development.MAX_BYTES
PHASES = ("first_pass", "repeat_pass")
BUDGET = {"max_ids": LIMIT, "max_bytes": MAX_BYTES}


def arm_plan():
    """Return comparable lane arms plus the default and failure controls."""
    plan = [
        {"name": "default", "kind": "default", "lanes": None},
        {"name": "full", "kind": "fused", "lanes": LANES},
    ]
    plan.extend(
        {"name": f"single:{lane}", "kind": "fused", "lanes": (lane,)} for lane in LANES
    )
    plan.extend(
        {
            "name": f"without:{lane}",
            "kind": "fused",
            "lanes": tuple(other for other in LANES if other != lane),
        }
        for lane in LANES
    )
    plan.extend(
        (
            {"name": "unavailable", "kind": "unavailable", "lanes": LANES},
            {"name": "missing_encoder", "kind": "missing_encoder", "lanes": LANES},
        )
    )
    return [dict(arm, budget=dict(BUDGET)) for arm in plan]


def _eligible_ids(candidate_ids, corpus):
    return {ident for ident in candidate_ids if corpus.get(ident) is True}


_UNSPECIFIED = object()


def score_case(
    case,
    raw_candidate_ids,
    final_ids,
    corpus,
    *,
    proposal_ids=_UNSPECIFIED,
    candidate_pool_observed=True,
    raw_unavailable=False,
    final_unavailable=False,
):
    """Score observed stages without treating an outage as a result."""
    admitted_ids = list(final_ids)
    if final_unavailable and admitted_ids:
        raise ValueError("unavailable final response cannot contain IDs")
    if candidate_pool_observed:
        if raw_candidate_ids is None:
            raise ValueError("observed candidate pool is missing its IDs")
        raw_ids = list(raw_candidate_ids)
    else:
        raw_ids = None
    if raw_unavailable:
        proposals = None
    elif proposal_ids is _UNSPECIFIED:
        proposals = list(raw_ids) if raw_ids is not None else None
    elif proposal_ids is None:
        proposals = None
    else:
        proposals = list(proposal_ids)

    checked = [ids for ids in (raw_ids, proposals) if ids is not None]
    checked.append(admitted_ids)
    if any(len(ids) != len(set(ids)) for ids in checked):
        raise ValueError("duplicate candidate ID in observation")
    if any(ident not in corpus for ids in checked for ident in ids):
        raise ValueError("candidate ID is outside the frozen corpus")

    expected = list(case["expected_ids"])
    answerable = case["answerable"]
    expected_set = set(expected)
    raw_full = (
        answerable and expected_set <= set(raw_ids) if raw_ids is not None else None
    )
    proposal_full = (
        answerable and expected_set <= set(proposals) if proposals is not None else None
    )
    full_success = (
        answerable and not final_unavailable and expected_set <= set(admitted_ids)
    )
    if full_success or not answerable:
        failure_stage = None
    elif final_unavailable or raw_unavailable:
        failure_stage = "unavailable"
    elif not candidate_pool_observed:
        failure_stage = "unobserved"
    elif not raw_full:
        failure_stage = "discovery"
    elif proposal_full is False:
        failure_stage = "ranking"
    elif proposal_full is None:
        failure_stage = "post_pool_unattributed"
    else:
        failure_stage = "admission"

    raw_eligible = _eligible_ids(raw_ids, corpus) if raw_ids is not None else None
    proposal_eligible = (
        _eligible_ids(proposals, corpus) if proposals is not None else None
    )
    admitted_eligible = (
        None if final_unavailable else _eligible_ids(admitted_ids, corpus)
    )
    return {
        "case_id": case["id"],
        "class": case["class"],
        "answerable": answerable,
        "expected_count": len(expected),
        "raw_candidate_ids": raw_ids,
        "raw_proposal_ids": proposals,
        "final_ids": None if final_unavailable else admitted_ids,
        "candidate_pool_observed": bool(candidate_pool_observed),
        "raw_full_chain_supplied": bool(raw_full) if raw_full is not None else None,
        "raw_proposal_full_chain_supplied": bool(proposal_full)
        if proposal_full is not None
        else None,
        "full_chain_success": bool(full_success) if answerable else None,
        "correct_abstention": (
            (not admitted_ids) if not answerable and not final_unavailable else None
        ),
        "failure_stage": failure_stage,
        "raw_expected_count": (
            len(expected_set & set(raw_ids)) if raw_ids is not None else None
        ),
        "raw_proposal_expected_count": (
            len(expected_set & set(proposals)) if proposals is not None else None
        ),
        "final_expected_count": (
            len(expected_set & set(admitted_ids)) if not final_unavailable else None
        ),
        "raw_eligible_distractors": (
            len(raw_eligible - expected_set) if raw_eligible is not None else None
        ),
        "raw_proposal_eligible_distractors": (
            len(proposal_eligible - expected_set)
            if proposal_eligible is not None
            else None
        ),
        "eligible_distractors": (
            len(admitted_eligible - expected_set)
            if admitted_eligible is not None
            else None
        ),
        "raw_ineligible_ids": (
            sorted(set(raw_ids) - raw_eligible) if raw_eligible is not None else None
        ),
        "raw_proposal_ineligible_ids": (
            sorted(set(proposals) - proposal_eligible)
            if proposal_eligible is not None
            else None
        ),
        "final_ineligible_ids": (
            sorted(set(admitted_ids) - admitted_eligible)
            if admitted_eligible is not None
            else None
        ),
        "negative_false_return": (
            (not answerable and bool(admitted_ids)) if not final_unavailable else None
        ),
        "raw_unavailable": bool(raw_unavailable),
        "final_unavailable": bool(final_unavailable),
    }


def _nearest_rank_p95(values):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


def summarize(rows):
    """Summarize one arm/pass while keeping unavailable stages out of rates."""
    if not rows:
        raise ValueError("cannot summarize an empty observation set")
    if len({row["case_id"] for row in rows}) != len(rows):
        raise ValueError("duplicate case in summary")

    def group_summary(group):
        answerable = [row for row in group if row["answerable"]]
        negatives = [row for row in group if not row["answerable"]]
        raw_ms = [
            row["raw_proposal_ms"]
            for row in group
            if row["raw_proposal_full_chain_supplied"] is not None
            and row.get("raw_proposal_ms") is not None
        ]
        final_ms = [
            row["final_admission_ms"]
            for row in group
            if not row["final_unavailable"]
            and row.get("final_admission_ms") is not None
        ]
        success_count = sum(row["full_chain_success"] is True for row in answerable)
        observed = [row for row in group if row["candidate_pool_observed"]]
        raw_observed_answerable = [
            row for row in answerable if row["raw_full_chain_supplied"] is not None
        ]
        raw_count = sum(
            row["raw_full_chain_supplied"] is True for row in raw_observed_answerable
        )
        proposal_observed = [
            row
            for row in answerable
            if row["raw_proposal_full_chain_supplied"] is not None
        ]
        proposal_count = sum(
            row["raw_proposal_full_chain_supplied"] is True for row in proposal_observed
        )
        proposal_rows = [
            row for row in group if row["raw_proposal_eligible_distractors"] is not None
        ]
        final_available = [row for row in group if not row["final_unavailable"]]
        return {
            "query_count": len(group),
            "answerable_count": len(answerable),
            "full_chain_successes": success_count,
            "full_chain_success_rate": success_count / len(answerable)
            if answerable
            else None,
            "observed_candidate_pools": len(observed),
            "unobserved_candidate_pools": sum(
                not row["candidate_pool_observed"] for row in group
            ),
            "raw_observed_answerable_count": len(raw_observed_answerable),
            "raw_full_chain_supplied": (raw_count if raw_observed_answerable else None),
            "raw_full_chain_supply_rate": (
                raw_count / len(answerable)
                if answerable and raw_observed_answerable
                else None
            ),
            "raw_full_chain_supply_coverage": (
                len(raw_observed_answerable) / len(answerable) if answerable else None
            ),
            "raw_proposal_observed_answerable_count": len(proposal_observed),
            "raw_proposal_full_chain_supplied": (
                proposal_count if proposal_observed else None
            ),
            "raw_proposal_full_chain_supply_rate": (
                proposal_count / len(answerable)
                if answerable and proposal_observed
                else None
            ),
            "raw_proposal_full_chain_supply_coverage": (
                len(proposal_observed) / len(answerable) if answerable else None
            ),
            "discovery_misses": sum(
                row["failure_stage"] == "discovery" for row in answerable
            ),
            "ranking_misses": sum(
                row["failure_stage"] == "ranking" for row in answerable
            ),
            "admission_misses": sum(
                row["failure_stage"] == "admission" for row in answerable
            ),
            "post_pool_unattributed_misses": sum(
                row["failure_stage"] == "post_pool_unattributed" for row in answerable
            ),
            "unobserved_candidate_pool_misses": sum(
                row["failure_stage"] == "unobserved" for row in answerable
            ),
            "raw_unavailable": sum(row["raw_unavailable"] for row in group),
            "final_unavailable": sum(row["final_unavailable"] for row in group),
            "negative_count": len(negatives),
            "negative_false_returns": sum(
                row["negative_false_return"] is True for row in negatives
            ),
            "correct_abstentions": sum(
                row["correct_abstention"] is True for row in negatives
            ),
            "raw_eligible_distractors": sum(
                row["raw_eligible_distractors"] or 0 for row in observed
            ),
            "raw_proposal_eligible_distractors": (
                sum(row["raw_proposal_eligible_distractors"] for row in proposal_rows)
                if proposal_rows
                else None
            ),
            "eligible_distractors": sum(
                row["eligible_distractors"] or 0 for row in final_available
            ),
            "raw_ineligible_returns": sum(
                len(row["raw_ineligible_ids"] or ()) for row in observed
            ),
            "raw_proposal_ineligible_returns": (
                sum(
                    len(row["raw_proposal_ineligible_ids"] or ())
                    for row in proposal_rows
                )
                if proposal_rows
                else None
            ),
            "final_ineligible_returns": sum(
                len(row["final_ineligible_ids"] or ()) for row in final_available
            ),
            "raw_proposal_p95_ms": _nearest_rank_p95(raw_ms),
            "final_admission_p95_ms": _nearest_rank_p95(final_ms),
            "raw_proposal_mean_ms": fmean(raw_ms) if raw_ms else None,
            "final_admission_mean_ms": fmean(final_ms) if final_ms else None,
        }

    classes = sorted({row["class"] for row in rows})
    return {
        "overall": group_summary(rows),
        "by_class": {
            kind: group_summary([row for row in rows if row["class"] == kind])
            for kind in classes
        },
    }


def _native_from(template, token=None):
    return cognition.Native(
        template._store,
        template._token if token is None else token,
    )


def _normalize_raw(result):
    if isinstance(result, dict):
        if result == {"status": "unavailable"}:
            return None, True, None
        raise ValueError("malformed raw candidate response")
    if not isinstance(result, list):
        raise ValueError("malformed raw candidate response")
    ids = [row["id"] for row in result]
    statuses = result[0].get("lane_status", {}) if result else {}
    return ids, False, statuses


def _normalize_final(result):
    if not isinstance(result, dict) or result.get("status") not in {
        "supported",
        "abstained",
        "unavailable",
    }:
        raise ValueError("malformed final admission response")
    if result["status"] == "unavailable":
        return [], True
    results = result.get("results")
    if not isinstance(results, list):
        raise ValueError("malformed final result list")
    if bool(results) != (result["status"] == "supported"):
        raise ValueError("status and final result list disagree")
    return [row["id"] for row in results], False


def _trace_default(source, query):
    captured = []
    observed = False
    original = cognition._select_candidates

    def observe(*args, **kwargs):
        nonlocal observed
        observed = True
        candidates = args[4]
        captured.extend(
            {"id": row["id"], "candidate_sources": ["lexical"]} for row in candidates
        )
        return original(*args, **kwargs)

    with patch.object(cognition, "_select_candidates", observe):
        result = source.select(query, BUDGET)
    return result, captured, observed


def _trace_fused(source, query, lanes):
    captured = []
    observed = False
    original = fused_structured.structured_candidates

    def observe(text, fused, active):
        nonlocal observed
        observed = True
        captured.extend(
            {
                "id": row["id"],
                "candidate_sources": list(row.get("candidate_sources", ())),
                "lane_status": dict(row.get("lane_status", {})),
            }
            for row in fused
        )
        return original(text, fused, active)

    with patch.object(fused_structured, "structured_candidates", observe):
        result = source.fused_candidates(query, limit=LIMIT, lanes=lanes, abstain=True)
    return result, captured, observed


def _case_observation(source, case, arm, corpus, key_map):
    query = case["query"]
    kind = arm["kind"]
    lane_status = None
    raw_pool = None
    pool_observed = False
    proposal_ids = None
    raw_unavailable = False
    final_unavailable = False
    if kind == "default":
        started = perf_counter()
        decision, raw_pool, pool_observed = _trace_default(source, query)
        elapsed = (perf_counter() - started) * 1000
        final_ids = [ref["id"] for ref in decision["refs"]]
        raw_ids = [row["id"] for row in raw_pool] if pool_observed else None
        raw_time = None
        final_time = elapsed
        raw_unavailable = final_unavailable = decision.get("status") == "unavailable"
        lane_status = None if raw_unavailable else {"lexical": "available"}
    elif kind == "unavailable":
        started = perf_counter()
        raw_response = source.fused_candidates(
            query, limit=LIMIT, lanes=arm["lanes"], abstain=False
        )
        raw_time = (perf_counter() - started) * 1000
        proposal_ids, raw_unavailable, lane_status = _normalize_raw(raw_response)
        started = perf_counter()
        final_response = source.fused_candidates(
            query, limit=LIMIT, lanes=arm["lanes"], abstain=True
        )
        final_time = (perf_counter() - started) * 1000
        final_ids, final_unavailable = _normalize_final(final_response)
        raw_ids = None
    else:
        started = perf_counter()
        raw_response = source.fused_candidates(
            query, limit=LIMIT, lanes=arm["lanes"], abstain=False
        )
        raw_time = (perf_counter() - started) * 1000
        proposal_ids, raw_unavailable, lane_status = _normalize_raw(raw_response)
        started = perf_counter()
        final_response, raw_pool, pool_observed = _trace_fused(
            source, query, arm["lanes"]
        )
        final_time = (perf_counter() - started) * 1000
        final_ids, final_unavailable = _normalize_final(final_response)
        raw_ids = [row["id"] for row in raw_pool] if pool_observed else None

    fixture_raw_ids = None if raw_ids is None else [key_map[ident] for ident in raw_ids]
    fixture_proposal_ids = (
        None if proposal_ids is None else [key_map[ident] for ident in proposal_ids]
    )
    fixture_final_ids = [key_map[ident] for ident in final_ids]
    if raw_pool is not None:
        for row in raw_pool:
            row["id"] = key_map[row["id"]]
    scored = score_case(
        case,
        fixture_raw_ids,
        fixture_final_ids,
        corpus,
        proposal_ids=fixture_proposal_ids,
        candidate_pool_observed=pool_observed,
        raw_unavailable=raw_unavailable,
        final_unavailable=final_unavailable,
    )
    scored.update(
        arm=arm["name"],
        raw_proposal_ms=raw_time,
        final_admission_ms=final_time,
        lane_status=lane_status,
        raw_lane_sources=(
            {row["id"]: row.get("candidate_sources", []) for row in raw_pool}
            if pool_observed
            else None
        ),
    )
    return scored


def _pinned_encoder():
    model_dir = Path(cog_token.default_model_dir()).resolve()
    started = perf_counter()
    encoder = cog_token.OnnxMiniLMEncoder(str(model_dir))
    encoder.encode(["public native lane readiness probe"])
    setup_ms = (perf_counter() - started) * 1000
    return model_dir, encoder, setup_ms


def bindings():
    """Identify the synthetic fixture, diagnostic, and measured candidate."""
    return {
        "fixture_sha256": development.FIXTURE_SHA256,
        "runner_sha256": provenance.file_digest(__file__),
        "development_runner_sha256": provenance.file_digest(development.__file__),
        "requested_threads": development.requested_threads(),
        "binding_helper_sha256": provenance.file_digest(provenance.__file__),
        "engine_and_seed_sha256": provenance.candidate_digest(),
    }


def _verify_bindings_unchanged(before):
    if bindings() != before:
        raise RuntimeError("diagnostic inputs changed during run")


def run():
    """Measure the frozen synthetic suite, returning JSON-safe diagnostics."""
    data = development.load_suite()
    before = bindings()
    sizes = sorted(
        (len(row["payload"].encode("utf-8")) for row in data["corpus"]), reverse=True
    )
    if len(sizes) > 64 or sum(sizes[:LIMIT]) > MAX_BYTES:
        raise ValueError("fixture exceeds the shared candidate or byte budget")

    model_dir, encoder, encoder_setup_ms = _pinned_encoder()
    with TemporaryDirectory(prefix="native-lanes-v023-") as tmp:
        template, key_map = development.seed(
            Path(tmp) / "fixture.sqlite3", data["corpus"]
        )
        corpus = {row["id"]: row["eligible"] for row in data["corpus"]}
        plan = arm_plan()
        observations = []
        for arm in plan:
            if arm["kind"] == "unavailable":
                source = _native_from(template, token="not-a-real-token")
            else:
                source = _native_from(template)
                if arm["kind"] == "fused":
                    source._fused_dense_encoder = encoder
                    source._fused_dense_encoder_key = (str(model_dir), encoder.name)
            if arm["kind"] == "missing_encoder":
                source = _native_from(template)
                missing = Path(tmp) / "missing-pinned-model"
                with patch.object(
                    cog_token, "default_model_dir", return_value=str(missing)
                ):
                    for phase in PHASES:
                        for case in data["cases"]:
                            row = _case_observation(source, case, arm, corpus, key_map)
                            row["phase"] = phase
                            observations.append(row)
                continue
            for phase in PHASES:
                for case in data["cases"]:
                    row = _case_observation(source, case, arm, corpus, key_map)
                    row["phase"] = phase
                    observations.append(row)

        expected = Counter(case["id"] for case in data["cases"])
        by_arm = {}
        for arm in plan:
            by_arm[arm["name"]] = {}
            for phase in PHASES:
                group = [
                    row
                    for row in observations
                    if row["arm"] == arm["name"] and row["phase"] == phase
                ]
                if Counter(row["case_id"] for row in group) != expected:
                    raise ValueError("incomplete or duplicate case coverage")
                by_arm[arm["name"]][phase] = summarize(group)

    _verify_bindings_unchanged(before)
    return {
        "scope": "public-development-only",
        "source_sha256": before["runner_sha256"],
        "fixture_sha256": before["fixture_sha256"],
        "bindings": before,
        "case_count": len(data["cases"]),
        "class_names": sorted({case["class"] for case in data["cases"]}),
        "budget": dict(BUDGET),
        "candidate_caps": {"per_lane": 64, "union": 128, "result_limit": LIMIT},
        "encoder": {
            "model_dir": "default_model_dir()",
            "fingerprint": encoder.fingerprint,
            "setup_and_readiness_ms": encoder_setup_ms,
            "setup_included_in_request_latency": False,
        },
        "timing_note": (
            "Encoder setup/readiness is excluded from request times. Default arms time one "
            "_trace_default/source.select call as final_admission_ms (including pool-capture "
            "wrapper overhead) and leave raw_proposal_ms null. Fused arms time separate raw "
            "abstain=False and final abstain=True calls; final tracing overhead is included. "
            "first_pass and repeat_pass are warmed request passes, not cold-process measurements."
        ),
        "arms": [arm["name"] for arm in plan],
        "by_arm": by_arm,
        "observations": observations,
        "key_map_count": len(key_map),
    }


def main():
    report = run()
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
