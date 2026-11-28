"""Frozen synthetic public sequence contract/work-count study, not model task gain."""

import hashlib
import json
import platform
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store

CORPUS = [
    "Cedar | step:2 | Verify result",
    "Cedar | step:0 | Capture evidence",
    "Cedar | step:1 | Review candidate",
    "Birch | step:0 | Keep alternative",
    "Cedar | step:01 | Invalid position",
]
QUERIES = [("Cedar", [0, 1, 2]), ("Birch", [0]), ("Unknown", [])]


def main():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "memory.db"
        service = Service(Store(path))
        facts = []
        for content in CORPUS:
            fact = service.dispatch(
                "remember", {"content": content, "source": "synthetic:sequence-v1"}
            )
            service.dispatch(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            facts.append(fact)
        results, arms = [], []
        for projected in (False, True):
            if projected:
                service.dispatch("bsc_rebuild", {"fact_ids": [f["id"] for f in facts]})
            reader = Service(Store(path, read_only=True, initialize=False))
            responses, timings = [], []
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                for episode, _ in QUERIES:
                    start = time.perf_counter()
                    responses.append(
                        reader.dispatch("bsc_sequence_recall", {"episode": episode})
                    )
                    timings.append(round((time.perf_counter() - start) * 1000, 3))
            results.append(responses)
            arms.append(
                {
                    "projected": projected,
                    "sequence_value_atom_calls": sum(
                        '"native-bsc-sequence-v1","value"' in c.args[0]
                        for c in atoms.call_args_list
                    ),
                    "local_service_ms": timings,
                }
            )
        exact = sum(
            [r["position"] for r in response["results"]] == expected
            for response, (_, expected) in zip(results[1], QUERIES, strict=True)
        )
        assert results[0] == results[1] and exact == len(QUERIES)
        for response in results[1]:
            for row in response["results"]:
                assert row["citation"]["fact_id"] == row["id"]
                assert (
                    row["source_content_sha256"]
                    == hashlib.sha256(row["content"].encode()).hexdigest()
                )
        with service.store.read_connection() as db:
            count = db.execute("SELECT count(*) FROM native_bsq_projection").fetchone()[
                0
            ]
        service.dispatch("forget", {"id": facts[2]["id"]})
        after = Service(Store(path, read_only=True, initialize=False)).dispatch(
            "bsc_sequence_recall", {"episode": "Cedar"}
        )
        report = {
            "version": "bsc-sequence-literal-v1",
            "corpus_records": len(CORPUS),
            "corpus_sha256": hashlib.sha256(
                json.dumps(CORPUS, ensure_ascii=False, separators=(",", ":")).encode()
            ).hexdigest(),
            "queries_per_arm": len(QUERIES),
            "exact_position_result_sets": exact,
            "public_responses_equal": results[0] == results[1],
            "projected_sequence_rows": count,
            "arms": arms,
            "after_forget_positions": [r["position"] for r in after["results"]],
            "model_task_gain_measured": False,
            "semantic_gain_measured": False,
            "scope": "synthetic-literal-contract-and-work-count-not-relay-or-tail-latency",
            "interpreter": sys.executable,
            "python": platform.python_version(),
            "engine_module": str(
                Path(sys.modules[Store.__module__].__file__).resolve()
            ),
        }
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
