"""Storage cost vs recall for compressed embedding tiers, with rerank accounting.

Encodings are scored on one synthetic topic-conditioned corpus so the only thing
that changes between arms is the encoding:

  fp32 (exact) | fp16 | int8 | sign-binary | sparse top-k | BSC 8192-bit

Then the int8 arm is extended with a top-K fp32 rerank, and the report charges
the storage of the fp32 originals explicitly, because a rerank that needs the
originals does not save space unless the originals exist for another reason.

Synthetic data only: 768-d unit vectors built from 200 latent topic centroids
plus Gaussian noise. No production vectors are read. Byte costs are payload
bytes per memory; index construction time and query latency are reported
separately, per benchmarks/recall-protocol.md.

Run: python -m benchmarks.bench_storage_encodings [--sizes 10000,100000]
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np

DIM = 768
BSC_DIM = 8192          # palimpsest HOLOGRAPHIC DEFAULT_DIMENSIONS (bits)
SPARSE_K = 64
CLUSTERS = 200
NOISE = 0.55
QUERIES = 200
TOP_K = 10
RERANK_K = 100
POPCOUNT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

BYTES = {
    "dense_fp32": DIM * 4,
    "dense_fp16": DIM * 2,
    "int8_scalar": DIM + 4,
    "binary_sign": DIM // 8,
    f"sparse_top{SPARSE_K}": SPARSE_K * 3,
    f"bsc_{BSC_DIM}_bit": BSC_DIM // 8,
}


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def build_corpus(n: int, rng: np.random.Generator, centers: np.ndarray) -> np.ndarray:
    idx = rng.integers(0, len(centers), size=n)
    return _unit(centers[idx] + rng.normal(0, NOISE, size=(n, DIM)).astype(np.float32)).astype(np.float32)


def _int8(a: np.ndarray):
    scale = (np.abs(a).max(axis=1, keepdims=True) / 127.0).astype(np.float32)
    return (a / scale).astype(np.int8), scale.ravel()


def _sparse(a: np.ndarray):
    idx = np.argpartition(-np.abs(a), SPARSE_K, axis=1)[:, :SPARSE_K]
    return idx.astype(np.uint16), np.take_along_axis(a, idx, axis=1).astype(np.float32)


def _sparse_score(db, q):
    idx, val = db
    dense = np.zeros((idx.shape[0], DIM), dtype=np.float32)
    np.put_along_axis(dense, idx.astype(np.intp), val, axis=1)
    qd = np.zeros(DIM, dtype=np.float32)
    np.put_along_axis(qd, q[0][0].astype(np.intp), q[1][0], axis=0)
    return dense @ qd


def _latency(fn, queries) -> dict:
    samples = []
    for q in queries:
        t0 = time.perf_counter()
        fn(q)
        samples.append((time.perf_counter() - t0) * 1000)
    return {
        "p50_ms": round(float(np.percentile(samples, 50)), 3),
        "p95_ms": round(float(np.percentile(samples, 95)), 3),
    }


def score_arm(name, x, queries, truth, encode, score, bytes_per_memory=None):
    t0 = time.perf_counter()
    enc = encode(x)
    build_s = time.perf_counter() - t0
    hits, misses = 0, 0
    for qi, q in enumerate(queries):
        s = score(enc, encode(q[None, :]))
        top = np.argpartition(-s, TOP_K)[:TOP_K]
        hits += len(set(top.tolist()) & set(truth[qi]))
        misses += 1
    lat = _latency(lambda q: score(enc, encode(q[None, :])), queries)
    return {
        "arm": name,
        "bytes_per_memory": bytes_per_memory or BYTES[name],
        f"recall@{TOP_K}": round(hits / (TOP_K * len(queries)), 4),
        "index_build_s": round(build_s, 3),
        "index_vectors_per_s": int(len(x) / build_s) if build_s else None,
        **lat,
    }


def rerank_arm(x, queries, truth):
    """int8 candidates -> fp32 rerank of the top RERANK_K, with storage charged."""
    codes, scale = _int8(x)
    ceil_hits, hits, rendered = 0, 0, 0
    for qi, q in enumerate(queries):
        qc, qs = _int8(q[None, :])
        raw = (codes.astype(np.int32) @ qc.astype(np.int32).T).ravel() * scale
        cand = np.argpartition(-raw, RERANK_K)[:RERANK_K]
        ceil_hits += len(set(cand.tolist()) & set(truth[qi]))      # candidate ceiling
        exact = x[cand] @ q                                    # fp32 rerank
        top = cand[np.argpartition(-exact, TOP_K)[:TOP_K]]
        hits += len(set(top.tolist()) & set(truth[qi]))
        rendered += len(cand)

    def one(q):
        qc, _ = _int8(q[None, :])
        raw = (codes.astype(np.int32) @ qc.astype(np.int32).T).ravel() * scale
        cand = np.argpartition(-raw, RERANK_K)[:RERANK_K]
        x[cand] @ q
    lat = _latency(one, queries)
    return {
        "arm": f"int8_plus_fp32_rerank_top{RERANK_K}",
        "bytes_per_memory_int8": BYTES["int8_scalar"],
        "bytes_per_memory_with_fp32_retained": BYTES["int8_scalar"] + BYTES["dense_fp32"],
        "candidate_recall_ceiling": round(ceil_hits / (TOP_K * len(queries)), 4),
        f"recall@{TOP_K}": round(hits / (TOP_K * len(queries)), 4),
        "reranked_per_query": rendered // len(queries),
        **lat,
    }


def run_size(n: int, rng, centers, queries, bsc_proj) -> dict:
    x = build_corpus(n, rng, centers)
    truth = [set(np.argpartition(-(x @ q), TOP_K)[:TOP_K].tolist()) for q in queries]
    arms = [
        score_arm("dense_fp32", x, queries, truth,
                  lambda a: a, lambda db, q: (db @ q[0]).ravel()),
        score_arm("dense_fp16", x, queries, truth,
                  lambda a: a.astype(np.float16),
                  lambda db, q: (db.astype(np.float32) @ q[0].astype(np.float32)).ravel()),
        score_arm("int8_scalar", x, queries, truth, _int8,
                  lambda db, q: ((db[0].astype(np.int32) @ q[0].astype(np.int32).T).ravel() * db[1])),
        score_arm("binary_sign", x, queries, truth,
                  lambda a: np.packbits(a > 0, axis=1),
                  lambda db, q: -POPCOUNT[np.bitwise_xor(db, q[0])].sum(axis=1)),
        score_arm(f"sparse_top{SPARSE_K}", x, queries, truth, _sparse, _sparse_score),
        score_arm(f"bsc_{BSC_DIM}_bit", x, queries, truth,
                  lambda a: np.packbits((a @ bsc_proj.T) > 0, axis=1),
                  lambda db, q: -POPCOUNT[np.bitwise_xor(db, q[0])].sum(axis=1).astype(np.int64)),
    ]
    arms.append(rerank_arm(x, queries, truth))
    return {"n": n, "arms": arms}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="10000,100000")
    parser.add_argument("--out", default="benchmarks/storage_encodings_results.json")
    args = parser.parse_args()

    rng = np.random.default_rng(7)
    centers = _unit(rng.normal(size=(CLUSTERS, DIM)).astype(np.float32))
    bsc_proj = rng.normal(size=(BSC_DIM, DIM)).astype(np.float32)
    qidx = rng.integers(0, CLUSTERS, size=QUERIES)
    queries = _unit(centers[qidx] + rng.normal(0, NOISE, size=(QUERIES, DIM)).astype(np.float32))

    report = {
        "corpus": {"kind": "synthetic topic-conditioned", "dim": DIM, "clusters": CLUSTERS,
                   "noise": NOISE, "queries": QUERIES, "top_k": TOP_K,
                   "rerank_k": RERANK_K, "production_vectors": False},
        "runs": [run_size(int(s), rng, centers, queries, bsc_proj) for s in args.sizes.split(",")],
    }
    report["classification"] = {
        "retrieval_class": "full_scan_exploratory",
        "budget_compliant": False,
        "budget": {"max_logical_reads": 2, "max_candidates": 10, "max_returned": 5, "latency_ms": 150},
        "usable_for": "encoding size and recall trade-offs on a fixed corpus",
        "not_usable_for": "recall against the protocol's retrieval budget, or any comparison to bounded arms",
        "requires": "scoring the sealed holdout with a budgeted arm before any improvement claim",
    }

    out = Path(args.out)
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    for run in report["runs"]:
        print(f"=== n={run['n']:,}")
        for arm in run["arms"]:
            print(json.dumps(arm))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
