"""Content-free synthetic native-HMS scoring parity and public-path benchmark."""

import json
import platform
import statistics
import tempfile
import time
from pathlib import Path

from palimpsest import holographic
from palimpsest.native_hms import score_candidates
from palimpsest.service import Service
from palimpsest.store import Store


def main():
    query = "Cedar backup"
    rows = [
        {"id": str(i), "content": f"Cedar backup uses encrypted snapshot group {i}"}
        for i in range(50)
    ]
    old_times, new_times = [], []
    for _ in range(7):
        start = time.perf_counter()
        old = [holographic.HolographicIndex().score(query, r["content"]) for r in rows]
        old_times.append((time.perf_counter() - start) * 1000)
        start = time.perf_counter()
        new = score_candidates(query, rows)
        new_times.append((time.perf_counter() - start) * 1000)
        assert all(row["native_hms_status"] == "scored" for row in new)
        assert [round(value, 8) for value in old] == [
            row["bsc_similarity"] for row in new
        ]
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory) / "synthetic.db")
        for row in rows:
            fact = store.remember(row["content"], "synthetic:benchmark")
            store.provenance_repair(fact["id"], user_confirmed=True)
        service = Service(store)
        service.research.vector_provider = None
        service.research.vector_store = None
        start = time.perf_counter()
        response = service.dispatch("search_hybrid", {"query": query, "limit": 5})
        service_ms = (time.perf_counter() - start) * 1000
        assert len(response["results"]) == 5
        assert all(r["native_hms_status"] == "scored" for r in response["results"])
        assert not service.dispatch(
            "search_hybrid", {"query": "Cedar banking password"}
        )["results"]
    result = {
        "version": "native-hms-foundation-benchmark-v1",
        "python": platform.python_version(),
        "synthetic_only": True,
        "candidate_count": 50,
        "samples": 7,
        "raw_score_parity": True,
        "public_positive": True,
        "unsupported_abstention": True,
        "legacy_encoding_calls_per_sample": 100,
        "native_encoding_calls_per_sample": 51,
        "legacy_median_ms": round(statistics.median(old_times), 3),
        "native_median_ms": round(statistics.median(new_times), 3),
        "native_max_ms": round(max(new_times), 3),
        "public_call_ms": round(service_ms, 3),
        "interpretation": "local synthetic descriptive timing; not task gain or deployed latency",
    }
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
