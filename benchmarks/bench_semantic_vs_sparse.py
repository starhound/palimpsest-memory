"""Sparse vs a genuine semantic encoder, plus fusion, on one fixed fixture.

Encoder: local Ollama `nomic-embed-text` (768-d). Cache identity includes the
installed model digest and the preprocessing mode, so an unprefixed and a
prefixed embedding can never be mistaken for one another.

Preprocessing follows Nomic's model card: `search_document: ` for indexed
passages and `search_query: ` for incoming questions. The unprefixed run is kept
as a baseline so the effect of the prefixes is measured rather than assumed.

Query construction (deliberately not self-retrieval): each query is the opening
natural-language phrase of a passage, truncated to 12 tokens, and the label is
that passage.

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
import urllib.request
from pathlib import Path

import numpy as np

from benchmarks.bench_sparse_and_invalidation import BM25, MAX_CHUNK_TOKENS, load_passages

OLLAMA = "http://127.0.0.1:11434"
MODEL = "nomic-embed-text"
TOP_K = 10
CACHE = Path(__file__).resolve().parent / ".cache"
PREFIX = {"unprefixed": "", "prefixed": "search_document: "}
QUERY_PREFIX = {"unprefixed": "", "prefixed": "search_query: "}


def model_digest() -> str:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=30) as resp:
            tags = json.loads(resp.read())
    except OSError:
        return "unavailable"
    for m in tags.get("models", []):
        if str(m.get("name", "")).startswith(MODEL):
            return str(m.get("digest", "unknown"))
    return "unknown"


def embed(texts: list[str], batch: int = 32) -> np.ndarray:
    out = []
    t0 = time.perf_counter()
    for i in range(0, len(texts), batch):
        req = urllib.request.Request(
            f"{OLLAMA}/api/embed",
            data=json.dumps({"model": MODEL, "input": texts[i:i + batch]}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            out.extend(json.loads(resp.read())["embeddings"])
    elapsed = time.perf_counter() - t0
    x = np.asarray(out, dtype=np.float32)
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    print(f"embedded {len(texts)} texts in {elapsed:.1f}s ({len(texts)/elapsed:.1f}/s)")
    return x


def cached_embeddings(texts: list[str], kind: str, mode: str, digest: str) -> tuple[np.ndarray, str]:
    """Cache identity = model + digest + preprocessing mode + exact text hash."""
    CACHE.mkdir(exist_ok=True)
    text_hash = hashlib.sha256(("\n".join(texts)).encode()).hexdigest()[:16]
    path = CACHE / f"{kind}_{MODEL}_{digest[:12]}_{mode}_{text_hash}.npz"
    if path.exists():
        x = np.load(path)["x"]
    else:
        prefix = PREFIX[mode] if kind == "docs" else QUERY_PREFIX[mode]
        x = embed([prefix + t for t in texts])
        np.savez_compressed(path, x=x)
    return x, hashlib.sha256(x.tobytes()).hexdigest()[:16]


def spearman(a: np.ndarray, b: np.ndarray) -> float:
    ra = np.argsort(np.argsort(a)).astype(np.float64)
    rb = np.argsort(np.argsort(b)).astype(np.float64)
    ra -= ra.mean(); rb -= rb.mean()
    d = np.linalg.norm(ra) * np.linalg.norm(rb)
    return float(ra @ rb / d) if d else 0.0


def evaluate(docs, x, q, mode: str) -> dict:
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
        hits["fusion"] += int(i in np.argpartition(-(z(b) + z(s)), TOP_K)[:TOP_K])
    n = len(docs)
    return {
        "mode": mode,
        "spearman_bm25_vs_semantic": {
            "mean": round(float(np.mean(corr)), 4),
            "p10": round(float(np.percentile(corr, 10)), 4),
            "p90": round(float(np.percentile(corr, 90)), 4),
        },
        "mean_top10_overlap": round(float(np.mean(overlap)), 4),
        "recall@10": {k: round(v / n, 4) for k, v in hits.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="benchmarks/semantic_vs_sparse_results.json")
    args = parser.parse_args()

    passages = load_passages()
    docs = [p["tokens"] for p in passages]
    texts = [" ".join(p["tokens"][:MAX_CHUNK_TOKENS]) for p in passages]
    queries = [" ".join(p["tokens"][:12]) for p in passages]
    digest = model_digest() or "unavailable"

    report = {
        "encoder": {"model": MODEL, "dim": 768, "service": "local Ollama", "digest": digest,
                    "preprocessing": {"document": PREFIX["prefixed"], "query": QUERY_PREFIX["prefixed"]}},
        "corpus": {"passages": len(docs), "query": "opening 12 tokens of each passage",
                   "kind": "development fixture, not the sealed holdout"},
        "runs": [],
    }
    for mode in ("unprefixed", "prefixed"):
        x, xh = cached_embeddings(texts, "docs", mode, digest)
        q, qh = cached_embeddings(queries, "queries", mode, digest)
        result = evaluate(docs, x, q, mode)
        result["fixtures"] = {"docs_sha256_16": xh, "query_sha256_16": qh, "shape": list(x.shape)}
        report["runs"].append(result)
        print(json.dumps(result, indent=1), flush=True)

    report["classification"] = {
        "retrieval_class": "full_scan_exploratory",
        "budget_compliant": False,
        "budget": {"max_logical_reads": 2, "max_candidates": 10, "max_returned": 5, "latency_ms": 150},
        "usable_for": "encoding size and recall trade-offs on a fixed corpus",
        "not_usable_for": "recall against the protocol's retrieval budget, or any comparison to bounded arms",
        "requires": "scoring the sealed holdout with a budgeted arm before any improvement claim",
    }

    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
