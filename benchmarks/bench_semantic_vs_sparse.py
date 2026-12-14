"""Sparse vs a genuine semantic encoder, plus fusion, on one fixed fixture.

Encoder: local Ollama `nomic-embed-text` (768-d, digest recorded). Passages come
from this repository's public documentation via bench_sparse_and_invalidation, so
every arm scores identical text.

Query construction (deliberately not self-retrieval): each query is the opening
natural-language phrase of a passage, truncated to 12 tokens, and the label is
that passage. That gives both arms real phrasing rather than a bag of the
passage's own top-weighted terms.

Reports per-query Spearman (BM25 vs semantic) over all passages, mean top-10
overlap, and recall@10 for BM25, semantic, and z-normalised fusion.

Development fixture, not the sealed holdout: these queries share text with the
corpus and are not unseen author-written questions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import Counter
from pathlib import Path

import numpy as np

from benchmarks.bench_sparse_and_invalidation import BM25, MAX_CHUNK_TOKENS, load_passages

OLLAMA = "http://127.0.0.1:11434"
MODEL = "nomic-embed-text"
TOP_K = 10
CACHE = Path(__file__).resolve().parent / ".cache"


def embed(texts: list[str], batch: int = 32) -> np.ndarray:
    import urllib.request

    out = []
    t0 = time.perf_counter()
    for i in range(0, len(texts), batch):
        chunk = texts[i:i + batch]
        req = urllib.request.Request(
            f"{OLLAMA}/api/embed",
            data=json.dumps({"model": MODEL, "input": chunk}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = json.loads(resp.read())
        out.extend(payload["embeddings"])
    elapsed = time.perf_counter() - t0
    x = np.asarray(out, dtype=np.float32)
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    print(f"embedded {len(texts)} texts in {elapsed:.1f}s ({len(texts)/elapsed:.1f}/s)")
    return x


def cached_embeddings(texts: list[str], key: str) -> np.ndarray:
    CACHE.mkdir(exist_ok=True)
    digest = hashlib.sha256(("\n".join(texts)).encode()).hexdigest()[:16]
    path = CACHE / f"{key}_{MODEL.replace(':', '_')}_{digest}.npz"
    if path.exists():
        return np.load(path)["x"]
    x = embed(texts)
    np.savez_compressed(path, x=x)
    return x


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra = np.argsort(np.argsort(a)).astype(np.float64)
    rb = np.argsort(np.argsort(b)).astype(np.float64)
    ra -= ra.mean(); rb -= rb.mean()
    d = np.linalg.norm(ra) * np.linalg.norm(rb)
    return float(ra @ rb / d) if d else 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="benchmarks/semantic_vs_sparse_results.json")
    args = parser.parse_args()

    passages = load_passages()
    docs = [p["tokens"] for p in passages]
    texts = [" ".join(p["tokens"][:MAX_CHUNK_TOKENS]) for p in passages]
    queries = [" ".join(p["tokens"][:12]) for p in passages]

    x = cached_embeddings(texts, "docs")
    q = cached_embeddings(queries, "queries")
    bm25 = BM25(docs)

    corr, overlap = [], []
    hits = {"bm25": 0, "semantic": 0, "fusion": 0}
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
        corr.append(spearman(b, s))
        b_top = np.argpartition(-b, TOP_K)[:TOP_K]
        s_top = np.argpartition(-s, TOP_K)[:TOP_K]
        overlap.append(len(set(b_top.tolist()) & set(s_top.tolist())) / TOP_K)
        hits["bm25"] += int(i in b_top)
        hits["semantic"] += int(i in s_top)
        z = lambda v: (v - v.mean()) / (v.std() or 1.0)
        f = z(b) + z(s)
        hits["fusion"] += int(i in np.argpartition(-f, TOP_K)[:TOP_K])

    n = len(docs)
    report = {
        "encoder": {"model": MODEL, "dim": int(x.shape[1]), "service": "local Ollama"},
        "corpus": {"passages": n, "query": "opening 12 tokens of each passage",
                   "kind": "development fixture, not the sealed holdout"},
        "spearman_bm25_vs_semantic": {
            "mean": round(float(np.mean(corr)), 4),
            "p10": round(float(np.percentile(corr, 10)), 4),
            "p90": round(float(np.percentile(corr, 90)), 4),
        },
        "mean_top10_overlap": round(float(np.mean(overlap)), 4),
        "recall@10": {k: round(v / n, 4) for k, v in hits.items()},
    }
    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
