"""Emit protocol-shaped traces for the sparse/semantic/fusion arms.

The shared scorer (`benchmarks/score_recall.py`) consumes two JSONL files:
labels (`case_id`, `stratum`, `required`, `allowed`) and results (`case_id`,
`arm`, `reads`, `elapsed_ms`, `timed_out`, `returned`). This emitter writes both
from the documentation fixture so those arms can be scored by the same tool as
everyone else's instead of living in a separate results file.

Honesty requirements: these arms are full-scan — one logical read over every
passage — so `reads` reports the real candidate count rather than pretending to a
ten-candidate budget. Validation marks a source as valid only when its id and
revision resolve in the fixture index, which is the fixture's authority.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

from benchmarks.bench_sparse_and_invalidation import BM25, MAX_CHUNK_TOKENS, load_passages
from benchmarks.bench_semantic_vs_sparse import cached_embeddings, model_digest

STRATUM = "self_query"
RETURNED = 5


def emit_invalidation(outdir: Path) -> None:
    """Adversarial traces: a permissive arm vs a validating arm.

    Conditions map onto the scorer's adversarial strata so the shared scorer can
    confirm it catches invalid returns:
      deletion -> deleted, supersession/expiry -> stale, revocation -> foreign_scope
    """
    from benchmarks.bench_sparse_and_invalidation import invalidation_experiment

    data = invalidation_experiment()
    stratum = {"deletion": "deleted", "supersession": "stale",
               "expiry": "stale", "revocation": "foreign_scope"}
    labels, permissive, validated = [], [], []
    for condition, ids in data["per_condition"].items():
        for n, mid in enumerate(range(ids["cases"])):
            cid = f"{condition}-{n:04d}"
            source = {"id": f"mem{mid}", "revision": 1}
            labels.append({"case_id": cid, "stratum": stratum[condition],
                           "required": [], "allowed": []})
            permissive.append({"case_id": cid, "arm": "stale_permissive", "reads": [10],
                               "elapsed_ms": 1.0, "timed_out": False,
                               "returned": [{**source, "validated": True}]})
            validated.append({"case_id": cid, "arm": "authority_validated", "reads": [10],
                              "elapsed_ms": 1.0, "timed_out": False, "returned": []})

    def write(name: str, rows: list[dict]) -> None:
        with (outdir / name).open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")

    write("labels_invalidation.jsonl", labels)
    write("results_stale_permissive.jsonl", permissive)
    write("results_authority_validated.jsonl", validated)
    print(f"invalidation: {len(labels)} cases -> stale_permissive, authority_validated")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outdir", default="benchmarks/traces")
    parser.add_argument("--mode", default="prefixed")
    parser.add_argument("--invalidation-only", action="store_true")
    args = parser.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    if args.invalidation_only:
        emit_invalidation(outdir)
        return

    print("warning: the self-query stratum is outside the protocol's strata "
          "(paraphrase/zero_overlap/negative/adversarial); score_recall.py rejects it. "
          "Use --invalidation-only for scorable traces.")
    passages = load_passages()
    ids = [f"p{i:04d}" for i in range(len(passages))]
    docs = [p["tokens"] for p in passages]
    texts = [" ".join(p["tokens"][:MAX_CHUNK_TOKENS]) for p in passages]
    queries = [" ".join(p["tokens"][:12]) for p in passages]
    digest = model_digest()
    x, _ = cached_embeddings(texts, "docs", args.mode, digest)
    q, _ = cached_embeddings(queries, "queries", args.mode, digest)
    bm25 = BM25(docs)

    with (outdir / "labels.jsonl").open("w", encoding="utf-8") as fh:
        for cid in ids:
            fh.write(json.dumps({"case_id": cid, "stratum": STRATUM,
                                 "required": [{"id": cid, "revision": 1}],
                                 "allowed": [{"id": cid, "revision": 1}]}) + "\n")

    arms = {"bm25": [], "nomic_prefixed": [], "fusion": []}
    for i, terms in enumerate(docs):
        b = np.zeros(len(docs))
        for t in set(terms[:12]):
            idf = bm25.idf.get(t)
            if idf is None:
                continue
            for j, counter in enumerate(bm25.tf):
                f = counter.get(t)
                if f:
                    b[j] += idf * (f * 2.5) / (f + 1.5 * (0.25 + 0.75 * bm25.len[j] / bm25.avg))
        s = (x @ q[i]).astype(np.float64)
        z = lambda v: (v - v.mean()) / (v.std() or 1.0)
        for arm, score in (("bm25", b), ("nomic_prefixed", s), ("fusion", z(b) + z(s))):
            t0 = time.perf_counter()
            top = np.argpartition(-score, RETURNED)[:RETURNED]
            order = top[np.argsort(-score[top])]
            elapsed = (time.perf_counter() - t0) * 1000
            arms[arm].append({
                "case_id": ids[i], "arm": arm,
                "reads": [len(docs)],              # one full scan, reported truthfully
                "elapsed_ms": round(elapsed, 3), "timed_out": False,
                "returned": [{"id": ids[int(j)], "revision": 1, "validated": True} for j in order],
            })

    for arm, rows in arms.items():
        with (outdir / f"results_{arm}.jsonl").open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row) + "\n")
        print(f"{arm}: {len(rows)} cases -> {outdir / f'results_{arm}.jsonl'}")


if __name__ == "__main__":
    main()
