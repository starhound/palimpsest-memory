"""Frozen synthetic public-path work-count comparison, not semantic/task gain."""

import hashlib
import json
import os
import platform
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from scripts.benchmark_bsc_association import CASES, CORPUS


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
        path = Path(directory) / "memory.db"
        service = Service(Store(path))
        facts = []
        for content in CORPUS:
            fact = service.dispatch(
                "remember",
                {"content": content, "source": "synthetic:association-projection-v1"},
            )
            service.dispatch(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            facts.append(fact)
        arms = []
        responses = []
        for projected in (False, True):
            if projected:
                service.dispatch("bsc_rebuild", {"fact_ids": [f["id"] for f in facts]})
                service = Service(Store(path, read_only=True, initialize=False))
            current = []
            samples = []
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                for subject, relation, expected in CASES:
                    start = time.perf_counter()
                    response = service.dispatch(
                        "bsc_association_recall",
                        {"subject": subject, "relation": relation},
                    )
                    samples.append(round((time.perf_counter() - start) * 1000, 3))
                    assert sorted(r["value"] for r in response["results"]) == expected
                    assert all(
                        r["citation"]["fact_id"] == r["id"] for r in response["results"]
                    )
                    current.append(response)
            arms.append(
                {
                    "projected": projected,
                    "atomic_calls": atoms.call_count,
                    "local_service_ms": samples,
                }
            )
            responses.append(current)
        assert responses[0] == responses[1]
        service = Service(Store(path, initialize=False))
        with service.store.read_connection() as db:
            count = db.execute("SELECT count(*) FROM native_bsa_projection").fetchone()[
                0
            ]
        assert count == 3
        service.dispatch("forget", {"id": facts[0]["id"]})
        after = service.dispatch(
            "bsc_association_recall", {"subject": "Cedar", "relation": "owner"}
        )
        assert after["results"] == []
        report = {
            "version": "bsc-association-projection-preflight-v1",
            "synthetic": True,
            "base_commit": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True
            ).strip(),
            "python": platform.python_version(),
            "records": len(CORPUS),
            "queries_per_arm": len(CASES),
            "corpus_sha256": hashlib.sha256(
                json.dumps(CORPUS, separators=(",", ":")).encode()
            ).hexdigest(),
            "public_responses_equal": responses[0] == responses[1],
            "projected_literal_rows": count,
            "lifecycle_after_forget": after["results"],
            "arms": arms,
            "semantic_gain_measured": False,
            "relay_latency_measured": False,
            "model_task_gain_measured": False,
            "latency_policy": "four descriptive Service calls per arm; no tail/general speed claim",
            "source_sha256": {
                p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                for p in (
                    "palimpsest/domains/bsc/bsc_association.py",
                    "palimpsest/domains/bsc/bsc_association_projection.py",
                    "palimpsest/domains/bsc/bsc_projection.py",
                    "scripts/benchmark_bsc_association_projection.py",
                )
            },
        }
        print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
