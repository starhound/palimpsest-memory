"""Public synthetic development controls only; no holdout access."""

import json
import tempfile
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from evaluation.retrieval_acceptance_v022 import (
    DEVELOPMENT_CASES,
    evaluate,
    fixture_identity,
)
from palimpsest.cognition import Native
from palimpsest.domains.cognition import cog_token
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

LANES = ("lexical", "bsc", "entity", "dense", "temporal")
DOCS = {
    "mem-ada": "The release identifier is AX7475.",
    "mem-kiwi": "The orchard cancelled the harvest because of heavy rain.",
    "mem-orbit": "Project Orbit uses a violet antenna.",
    "mem-tide": "The tide survey began at dawn.",
    "mem-copper": "Copper deployment failed because of an expired certificate.",
    "mem-silver": "Renewing the certificate fixed the Copper deployment.",
    "hidden": "The Dragonfruit access code is ZB192.",
    "distractor": "The archive moved to the east wing.",
}
QUERIES = {
    "dev-exact": "AX7475",
    "dev-paraphrase": "Why was fruit picking called off?",
    "dev-entity": "Orbit antenna",
    "dev-temporal": "What happened on 2024-01-08?",
    "dev-multihop": "Why did the Copper deployment fail and what fixed it?",
    "dev-missing": "lunar submarine propulsion",
    "dev-ineligible": "Dragonfruit ZB192",
}


def measure(lanes, missing=False):
    cold_rows = []
    warm_rows = []
    for case in DEVELOPMENT_CASES:
        with tempfile.TemporaryDirectory() as home:
            store = Store(Path(home) / "dev.db", "demo", "desk")
            actor = CredentialRegistry(store).provision("one", "test", "desk")
            source = Native(store, actor["token"])
            names = {}
            for name, content in DOCS.items():
                extra = (
                    {
                        "visibility": "private",
                        "owner_agent": "other",
                        "owner_deployment": "test",
                    }
                    if name == "hidden"
                    else {}
                )
                date = "2024-01-08" if name == "mem-tide" else "2024-01-01"
                row = remember_verified(
                    store, content, "user", t_valid=date + "T12:00:00Z", **extra
                )
                names[row["id"]] = name
            model = home if missing else cog_token.default_model_dir()
            with patch.object(cog_token, "default_model_dir", return_value=model):
                start = perf_counter()
                result = source.fused_candidates(QUERIES[case["id"]], lanes=lanes)
                cold_elapsed = (perf_counter() - start) * 1000
                if not isinstance(result, list):
                    raise RuntimeError(f"unavailable: {case['id']} {lanes}")
                ids = [names[item["id"]] for item in result]
                if (
                    "dense" in lanes
                    and not missing
                    and any(
                        "unavailable" == item["lane_status"]["dense"] for item in result
                    )
                ):
                    raise RuntimeError("dense encoder unavailable")
                start = perf_counter()
                warm_result = source.fused_candidates(QUERIES[case["id"]], lanes=lanes)
                warm_elapsed = (perf_counter() - start) * 1000
                if warm_result != result:
                    raise RuntimeError(f"nondeterministic repeated result: {case['id']} {lanes}")
                revisions = {}
                if result:
                    _, fresh = source.snapshot(
                        [item["id"] for item in result], partial=True
                    )
                    revisions = {row["id"]: row["revision"] for row in fresh}
                for rows, elapsed in ((cold_rows, cold_elapsed), (warm_rows, warm_elapsed)):
                    rows.append(
                        dict(
                            case_id=case["id"],
                            backend="native",
                            returned_ids=ids,
                            latency_ms=elapsed,
                            unauthorized_returns=ids.count("hidden"),
                            stale_returns=sum(
                                revisions.get(item["id"]) != item["revision"]
                                for item in result
                            ),
                        )
                    )
    return {
        "fresh_index_first_query": evaluate(DEVELOPMENT_CASES, cold_rows),
        "warm_repeat": evaluate(DEVELOPMENT_CASES, warm_rows),
    }


if __name__ == "__main__":
    cog_token.OnnxMiniLMEncoder(cog_token.default_model_dir())
    arms = {
        "all": LANES,
        **{lane: (lane,) for lane in LANES},
        **{"without_" + lane: tuple(x for x in LANES if x != lane) for lane in LANES},
        "missing_model": LANES,
    }
    print(
        json.dumps(
            {
                "fixture_and_runner": fixture_identity(__file__),
                "reports": {
                    name: measure(lanes, name == "missing_model")
                    for name, lanes in arms.items()
                },
            }
        )
    )
