"""Is the sparse/dense top-10 disagreement evidence of complementarity?

Both arms in bench_sparse_and_invalidation are built from the same tokens: BM25
from term statistics, and the 768-d arm from a hashed projection of the same term
counts. Before anyone builds hybrid fusion on the 0.3965 top-10 overlap, measure
how much the two rankings actually differ, and whether a trivial fusion beats
either arm.

Reports per-query Spearman correlation over the full passage set, plus recall@10
for BM25, dense, and a z-normalised linear fusion.
"""
from __future__ import annotations

import json
from collections import Counter

import numpy as np

from benchmarks.bench_sparse_and_invalidation import (
    QUERIES, TOP_K, BM25, dense_from_tokens, load_passages,
)


def rankdata(v: np.ndarray) -> np.ndarray:
    order = v.argsort()
    ranks = np.empty_like(order, dtype=np.float64)
    ranks[order] = np.arange(len(v))
    return ranks


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra, rb = rankdata(a), rankdata(b)
    ra -= ra.mean()
    rb -= rb.mean()
    denom = np.linalg.norm(ra) * np.linalg.norm(rb)
    return float(ra @ rb / denom) if denom else 0.0


def main() -> None:
    passages = load_passages()
    docs = [p["tokens"] for p in passages]
    bm25 = BM25(docs)
    vocab = {t: i for i, t in enumerate(sorted({t for d in docs for t in d}))}
    x = dense_from_tokens(passages, vocab)

    rng = np.random.default_rng(5)
    picks = rng.choice(len(passages), size=min(QUERIES, len(passages)), replace=False)

    corr, hits = [], {"bm25": 0, "dense": 0, "fusion": 0}
    overlaps = []
    for i in picks:
        own = Counter(passages[i]["tokens"])
        terms = [t for t, _ in sorted(own.items(), key=lambda kv: -kv[1] * bm25.idf.get(kv[0], 0))[:8]]

        b_scores = np.zeros(len(docs), dtype=np.float64)
        for t in set(terms):
            idf = bm25.idf.get(t)
            if idf is None:
                continue
            for j, counter in enumerate(bm25.tf):
                f = counter.get(t)
                if f:
                    b_scores[j] += idf * (f * 2.5) / (f + 1.5 * (0.25 + 0.75 * bm25.len[j] / bm25.avg))
        d_scores = (x @ x[i]).astype(np.float64)

        corr.append(spearman(b_scores, d_scores))

        b_top = np.argpartition(-b_scores, TOP_K)[:TOP_K].tolist()
        d_top = np.argpartition(-d_scores, TOP_K)[:TOP_K].tolist()
        overlaps.append(len(set(b_top) & set(d_top)) / TOP_K)
        hits["bm25"] += int(i in b_top)
        hits["dense"] += int(i in d_top)

        z = lambda v: (v - v.mean()) / (v.std() or 1.0)
        f_scores = z(b_scores) + z(d_scores)
        f_top = np.argpartition(-f_scores, TOP_K)[:TOP_K].tolist()
        hits["fusion"] += int(i in f_top)

    n = len(picks)
    report = {
        "passages": len(passages),
        "queries": n,
        "spearman_bm25_vs_dense": {
            "mean": round(float(np.mean(corr)), 4),
            "p10": round(float(np.percentile(corr, 10)), 4),
            "p90": round(float(np.percentile(corr, 90)), 4),
        },
        "mean_top10_overlap": round(float(np.mean(overlaps)), 4),
        "recall@10": {k: round(v / n, 4) for k, v in hits.items()},
        "note": "both arms derive from the same term counts; a high rank "
                "correlation means the 0.3965 overlap understates their agreement",
    }
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
