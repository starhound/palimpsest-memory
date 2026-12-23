"""Versioned synthetic public literal-role preflight, not a semantic gain study.

Run: PYTHONPATH=. python scripts/benchmark_bsc_association.py
Uses only a disposable local database; no provider, production data or production mutation.
"""

import hashlib
import json
import os
import platform
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store

CORPUS = (
    "Cedar | owner | Mira",
    "Mira | owner | Cedar",
    "Cedar | reviewer | Noor",
    "Cedar owner is Unstructured",
)
CASES = (
    ("Cedar", "owner", ["Mira"]),
    ("Mira", "owner", ["Cedar"]),
    ("Cedar", "reviewer", ["Noor"]),
    ("Cedar", "maintainer", []),
)


def main():
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
            },
        ),
    ):
        service = Service(Store(Path(directory) / "memory.db"))
        facts = []
        for text in CORPUS:
            fact = service.dispatch(
                "remember", {"content": text, "source": "synthetic:association-v1"}
            )
            service.dispatch(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            facts.append(fact)
        observations = []
        for subject, relation, expected in CASES:
            start = time.perf_counter()
            response = service.dispatch(
                "bsc_association_recall", {"subject": subject, "relation": relation}
            )
            elapsed = (time.perf_counter() - start) * 1000
            values = sorted(row["value"] for row in response["results"])
            observations.append(
                {
                    "subject": subject,
                    "relation": relation,
                    "expected": expected,
                    "actual": values,
                    "elapsed_ms": round(elapsed, 3),
                    "citations_match": all(
                        row["citation"]["fact_id"] == row["id"]
                        for row in response["results"]
                    ),
                }
            )
        service.dispatch("forget", {"id": facts[0]["id"]})
        after = service.dispatch(
            "bsc_association_recall", {"subject": "Cedar", "relation": "owner"}
        )
        report = {
            "version": "bsc-association-literal-preflight-v1",
            "corpus_sha256": hashlib.sha256(
                json.dumps(CORPUS, separators=(",", ":")).encode()
            ).hexdigest(),
            "base_commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
            "python": platform.python_version(),
            "synthetic": True,
            "queries": len(observations),
            "records": len(CORPUS),
            "exact_role_result_sets": sum(
                o["actual"] == o["expected"] and o["citations_match"]
                for o in observations
            ),
            "unsupported_returned": sum(
                len(set(o["actual"]) - set(o["expected"])) for o in observations
            ),
            "lifecycle_after_forget": [row["value"] for row in after["results"]],
            "semantic_gain_measured": False,
            "relay_latency_measured": False,
            "model_task_gain_measured": False,
            "observations": observations,
            "latency_policy": "four descriptive loopback Service calls; no tail/general speed claim",
            "source_sha256": {
                name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
                for name in (
                    "palimpsest/domains/bsc/bsc_association.py",
                    "scripts/benchmark_bsc_association.py",
                )
            },
        }
        print(json.dumps(report, indent=2, sort_keys=True))
        return (
            0
            if report["exact_role_result_sets"] == len(CASES)
            and not report["lifecycle_after_forget"]
            else 1
        )


if __name__ == "__main__":
    raise SystemExit(main())
