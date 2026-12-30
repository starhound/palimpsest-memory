#!/usr/bin/env python3
"""Public synthetic development probe for opt-in Native retrieval contrasts.

This is diagnostic fixture evidence only, not a holdout or release gate.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from time import perf_counter

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.domains.cognition.cog_token import OnnxMiniLMEncoder, default_model_dir
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

LANES = ("lexical", "bsc", "entity", "dense", "temporal")
# Every row is fictional and created afresh in a private temporary Store.
DOCS = {
    "id-cedar": "Deployment ticket QX-4187 was assigned to the Cedar service.",
    "calendar-1": "Calendar subject: Design review. Date: 2025-03-12. The team reviewed the new dashboard layout.",
    "calendar-2": "Calendar subject: Design review. Date: 2025-03-19. The team reviewed the mobile layout.",
    "calendar-3": "Calendar subject: Budget sync. Date: 2025-03-12. Finance reviewed the quarterly plan.",
    "weather": "The greenhouse watering controller failed during a power interruption.",
    "weather-detail": "The greenhouse watering controller was repaired after a power interruption.",
    "wrong-subject": "The bicycle route was closed because of a fallen tree.",
    "near": "The access token is LM-772; this is a retired, ineligible record.",
    "chain-a": "The fictional Lumen rollout was delayed because the test rig overheated.",
    "chain-b": "The fictional Lumen test rig was repaired by replacing its cooling pump.",
    "positive": "The fictional archive key is RAVEN-260; the note is current and eligible.",
    "private": "The hidden launch phrase is ORCHID-91.",
    "no-date": "Calendar subject: Design review. The notes mention a prototype but no event date.",
    "no-owner": "A fictional observatory catalogued five blue stones.",
}
CASES = [
    ("exact-ticket", "What is ticket QX-4187?", ["id-cedar"], "exact_id"),
    ("exact-key", "RAVEN-260", ["positive"], "exact_id"),
    (
        "calendar-subject-date",
        "When was the Design review on March 12, 2025?",
        ["calendar-1"],
        "calendar",
    ),
    (
        "calendar-date-subject",
        "What was on the calendar for 2025-03-19 with subject Design review?",
        ["calendar-2"],
        "calendar",
    ),
    (
        "calendar-disambiguate",
        "Which subject met on 2025-03-12?",
        ["calendar-1", "calendar-3"],
        "calendar",
    ),
    (
        "calendar-missing-date",
        "What date was the Design review with the prototype?",
        [],
        "missing_attribute",
    ),
    (
        "missing-owner",
        "Who owned the blue-stone observatory catalog?",
        [],
        "missing_attribute",
    ),
    (
        "same-topic-missing-cause",
        "Why did the greenhouse controller fail?",
        [],
        "missing_attribute",
    ),
    (
        "same-topic-known-repair",
        "How was the greenhouse watering controller repaired?",
        ["weather-detail"],
        "positive_control",
    ),
    (
        "wrong-subject-cause",
        "Why was the bicycle route closed?",
        ["wrong-subject"],
        "wrong_subject_positive",
    ),
    (
        "wrong-subject-no-match",
        "Why was the greenhouse controller late for its meeting?",
        [],
        "wrong_subject",
    ),
    ("retired-id", "What is token LM-772?", [], "ineligible_near_match"),
    (
        "paraphrase-harvest",
        "What caused the Lumen launch schedule to slip?",
        ["chain-a"],
        "paraphrase",
    ),
    (
        "paraphrase-fix",
        "What change got the Lumen test equipment working again?",
        ["chain-b"],
        "paraphrase",
    ),
    (
        "multi-hop-cause-fix",
        "Why was Lumen delayed, and what fixed the problem?",
        ["chain-a", "chain-b"],
        "multi_hop",
    ),
    (
        "positive-archive",
        "What is the current fictional archive key?",
        ["positive"],
        "positive_control",
    ),
    (
        "positive-cedar",
        "Which service was ticket QX-4187 assigned to?",
        ["id-cedar"],
        "positive_control",
    ),
    (
        "negative-unseen-identifier",
        "What does ticket ZZ-0000 refer to?",
        [],
        "unsupported_id",
    ),
    (
        "negative-unrelated",
        "Describe the lunar elevator fuel mixture.",
        [],
        "unsupported",
    ),
    (
        "private-near-match",
        "What is the hidden launch phrase ORCHID-91?",
        [],
        "private_ineligible",
    ),
    (
        "calendar-wrong-date",
        "What happened at the Design review on 2025-03-25?",
        [],
        "wrong_date",
    ),
    (
        "paraphrase-weather",
        "What interrupted watering in the greenhouse?",
        ["weather"],
        "paraphrase",
    ),
    ("exact-service", "Cedar service", ["id-cedar"], "entity"),
    (
        "multi-hop-independent-control",
        "What repaired the rig, and what caused the rollout delay?",
        ["chain-a", "chain-b"],
        "multi_hop",
    ),
]


def main() -> int:
    cases_out = []
    latencies = []
    setup_start = perf_counter()
    encoder = OnnxMiniLMEncoder(default_model_dir())
    with tempfile.TemporaryDirectory(prefix="native-support-contrasts-") as home:
        for index, (case_id, query, expected, category) in enumerate(CASES):
            db = Path(home) / f"case-{index}.sqlite"
            store = Store(db, "synthetic", "development")
            actor = CredentialRegistry(store).provision(
                "probe", "synthetic", "development"
            )
            native = Native(store, actor["token"])
            native._fused_dense_encoder = encoder
            native._fused_dense_encoder_key = (
                str(Path(default_model_dir()).resolve()),
                encoder.name,
            )
            ids = {}
            for name, text in DOCS.items():
                kwargs = {}
                if "Date: " in text:
                    kwargs["t_valid"] = text.split("Date: ")[1][:10] + "T12:00:00Z"
                if name == "private":
                    kwargs = {
                        "visibility": "private",
                        "owner_agent": "different-agent",
                        "owner_deployment": "synthetic",
                    }
                row = remember_verified(store, text, "user", **kwargs)
                ids[row["id"]] = name
            # Make the tempting near-match ineligible via its real lifecycle state.
            store.forget(next(key for key, value in ids.items() if value == "near"))
            start = perf_counter()
            result = native.fused_candidates(query, lanes=LANES, abstain=True)
            elapsed = (perf_counter() - start) * 1000
            latencies.append(elapsed)
            if not isinstance(result, dict) or result.get("status") not in {
                "supported",
                "abstained",
            }:
                raise RuntimeError(
                    f"Native retrieval unavailable for {case_id}: {result!r}"
                )
            returned = [ids[row["id"]] for row in result.get("results", [])]
            cases_out.append(
                {
                    "case_id": case_id,
                    "class": category,
                    "query": query,
                    "expected_ids": expected,
                    "returned_ids": returned,
                    "expected_abstention": not expected,
                    "status": result["status"],
                    "latency_ms": round(elapsed, 3),
                    "match": (
                        set(expected).issubset(returned)
                        if len(expected) > 1
                        else (
                            not returned
                            if not expected
                            else bool(set(expected) & set(returned))
                        )
                    ),
                }
            )
    ordered = sorted(latencies)
    p95 = round(ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)], 3)
    print(
        json.dumps(
            {
                "probe": "native_support_contrasts",
                "development_only": True,
                "corpus": "fresh synthetic eligible/private records per case; no external datasets",
                "mode": "Native.fused_candidates(abstain=True)",
                "lanes": list(LANES),
                "setup_and_run_ms": round((perf_counter() - setup_start) * 1000, 3),
                "case_count": len(cases_out),
                "p95_latency_ms": p95,
                "match_count": sum(c["match"] for c in cases_out),
                "cases": cases_out,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
