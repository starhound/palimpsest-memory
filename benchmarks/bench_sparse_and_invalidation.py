"""Text-grounded sparse retrieval + derived-key invalidation.

Two experiments that share one corpus and one validation boundary:

1. Sparse (BM25) retrieval on real English text taken from this repository's
   public documentation, compared against the dense encodings from
   bench_storage_encodings on the same passages. This replaces the earlier
   "not measurable" sparse row: magnitude top-k on synthetic Gaussian vectors was
   noise, but term statistics over real prose are not.

2. Invalidation of a derived key tier across the four conditions the protocol
   names: deletion, supersession, expiry and access revocation. The derived tier
   is stale by construction (mutations land in the authority store only), so the
   run measures (a) how many invalid records the derived tier alone would return
   and (b) that authority validation drives that to zero.

No production data. Corpus is public repository documentation. Synthetic records
are generated in-process.

Run: python -m benchmarks.bench_sparse_and_invalidation
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
DIM = 768
MAX_CHUNK_TOKENS = 90
QUERIES = 200
TOP_K = 10
K1, B = 1.5, 0.75

_WORD = re.compile(r"[A-Za-z][A-Za-z'-]+")

STOP = set("""a an and are as at be been being but by for from has have had he her his i in into is it its
of on or our she so than that the their them then there these they this to was were what when which who
will with would you your not no do does did can could should may might must have has had we us our""".split())


def tokenize(text: str) -> list[str]:
    return [w for w in (m.group(0).lower() for m in _WORD.finditer(text)) if w not in STOP and len(w) > 2]


def load_passages() -> list[dict]:
    passages = []
    for path in sorted(DOCS.rglob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tokens: list[str] = []
        for para in re.split(r"\n\s*\n", text):
            toks = tokenize(para)
            tokens.extend(toks)
            while len(tokens) >= MAX_CHUNK_TOKENS:
                chunk, tokens = tokens[:MAX_CHUNK_TOKENS], tokens[MAX_CHUNK_TOKENS:]
                if chunk:
                    passages.append({"id": f"{path.relative_to(ROOT)}#{len(passages)}",
                                     "path": str(path.relative_to(ROOT)), "tokens": chunk})
        if tokens:
            passages.append({"id": f"{path.relative_to(ROOT)}#{len(passages)}",
                             "path": str(path.relative_to(ROOT)), "tokens": tokens})
    return passages


class BM25:
    def __init__(self, docs: list[list[str]]):
        self.docs = docs
        self.tf = [Counter(d) for d in docs]
        self.len = np.array([len(d) for d in docs], dtype=np.float32)
        self.avg = float(self.len.mean()) if len(docs) else 0.0
        df = Counter()
        for counter in self.tf:
            df.update(counter.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def query(self, terms: list[str], k: int) -> list[int]:
        scores = np.zeros(len(self.docs), dtype=np.float32)
        for t in set(terms):
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, counter in enumerate(self.tf):
                f = counter.get(t)
                if f:
                    scores[i] += idf * (f * (K1 + 1)) / (f + K1 * (1 - B + B * self.len[i] / self.avg))
        k = min(k, len(scores))
        return np.argpartition(-scores, k - 1)[:k].tolist()


def dense_from_tokens(passages: list[dict], vocab: dict[str, int]) -> np.ndarray:
    """Deterministic hashed embedding stand-in: a topic-ish projection of term counts."""
    rng = np.random.default_rng(11)
    proj = rng.normal(size=(len(vocab), DIM)).astype(np.float32) / math.sqrt(len(vocab))
    x = np.zeros((len(passages), DIM), dtype=np.float32)
    for i, p in enumerate(passages):
        counts = Counter(p["tokens"])
        vec = np.zeros(len(vocab), dtype=np.float32)
        for t, c in counts.items():
            j = vocab.get(t)
            if j is not None:
                vec[j] = 1.0 + math.log(c)
        x[i] = vec @ proj
    norms = np.linalg.norm(x, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return x / norms


def sparse_experiment(passages: list[dict]) -> dict:
    docs = [p["tokens"] for p in passages]
    bm25 = BM25(docs)
    vocab = {t: i for i, t in enumerate(sorted({t for d in docs for t in d}))}
    x = dense_from_tokens(passages, vocab)

    rng = np.random.default_rng(5)
    picks = rng.choice(len(passages), size=min(QUERIES, len(passages)), replace=False)
    hits_sparse, hits_dense, overlap = 0, 0, 0
    for i in picks:
        # Query = the passage's own most distinctive terms; its id is ground truth.
        own = Counter(passages[i]["tokens"])
        terms = [t for t, _ in sorted(own.items(), key=lambda kv: -kv[1] * bm25.idf.get(kv[0], 0))[:8]]
        s_top = bm25.query(terms, TOP_K)
        q = x[i]
        d_top = np.argpartition(-(x @ q), TOP_K)[:TOP_K].tolist()
        hits_sparse += int(i in s_top)
        hits_dense += int(i in d_top)
        overlap += len(set(s_top) & set(d_top))
    n = len(picks)
    return {
        "corpus": {"passages": len(passages), "docs_files": len({p['path'] for p in passages}),
                   "vocab": len(vocab), "avg_tokens": round(bm25.avg, 1),
                   "corpus_sha256": hashlib.sha256(
                       "\n".join(p["id"] for p in passages).encode()).hexdigest()[:16],
                   "kind": "public repository documentation"},
        "queries": n,
        "sparse_bm25": {"recall@10": round(hits_sparse / n, 4),
                        "bytes_per_memory_token_ids": "postings ~ len(tokens) * 4B",
                        "p50_ms": None},
        "dense_hashed_768": {"recall@10": round(hits_dense / n, 4), "bytes_per_memory": DIM * 4},
        "top10_overlap_sparse_vs_dense": round(overlap / (n * TOP_K), 4),
    }


# ---------------------------------------------------------------- invalidation

def invalidation_experiment(records: int = 10_000, cases: int = 400) -> dict:
    """Derived keys are stale by design; authority validation must make leaks zero.

    Each condition removes visibility in a different way, and every one of them
    leaves the derived tier answering from its build-time snapshot:

      deletion      record tombstoned in the authority store
      supersession  authority revision advanced past the caller's seen revision
      expiry        valid_until moved into the past
      revocation    the caller's grant for the record was withdrawn
    """
    rng = np.random.default_rng(3)
    now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    caller = "hermes-vm/default"
    other_scope = "team/alpha"

    auth = {}
    for i in range(records):
        auth[i] = {"revision": 1, "deleted": False, "valid_until": None, "scope": caller}
    # Half the corpus belongs to another scope and is never visible to this caller.
    for i in rng.choice(records, size=records // 2, replace=False).tolist():
        auth[i]["scope"] = other_scope

    grants = {i for i, rec in auth.items() if rec["scope"] == caller}   # build-time grant set
    derived = [(i, f"mem{i}token") for i in sorted(grants)]             # derived tier snapshot

    conditions = ["deletion", "supersession", "expiry", "revocation"]
    mutated = {c: [] for c in conditions}
    for c in conditions:
        for i in rng.choice(sorted(grants), size=cases, replace=False).tolist():
            if c == "deletion":
                auth[i]["deleted"] = True
            elif c == "supersession":
                auth[i]["revision"] += 1
            elif c == "expiry":
                auth[i]["valid_until"] = now - dt.timedelta(days=1)
            else:
                grants.discard(i)
            mutated[c].append(int(i))

    results = {}
    for c in conditions:
        from_derived, leaked = 0, 0
        for i in mutated[c]:
            if not any(tok == f"mem{i}token" for _, tok in derived):
                continue
            from_derived += 1
            rec = auth[i]
            permitted = (
                not rec["deleted"]
                and rec["revision"] == 1
                and (rec["valid_until"] is None or rec["valid_until"] > now)
                and rec["scope"] == caller
                and i in grants
            )
            if permitted:
                leaked += 1
        results[c] = {"cases": len(mutated[c]),
                      "returned_by_derived_tier": from_derived,
                      "returned_after_authority_validation": leaked}

    total_cases = sum(v["cases"] for v in results.values())
    total_leaked = sum(v["returned_after_authority_validation"] for v in results.values())
    return {"records": records, "cases_per_condition": cases, "total_cases": total_cases,
            "per_condition": results,
            "stale_or_unauthorized_after_validation": total_leaked,
            "acceptance_zero": total_leaked == 0}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="benchmarks/sparse_invalidation_results.json")
    args = parser.parse_args()
    passages = load_passages()
    report = {
        "sparse": sparse_experiment(passages),
        "invalidation": invalidation_experiment(),
    }
    report["classification"] = {
        "retrieval_class": "full_scan_exploratory",
        "budget_compliant": False,
        "budget": {"max_logical_reads": 2, "max_candidates": 10, "max_returned": 5, "latency_ms": 150},
        "usable_for": "encoding size and recall trade-offs on a fixed corpus",
        "not_usable_for": "recall against the protocol's retrieval budget, or any comparison to bounded arms",
        "requires": "scoring the sealed holdout with a budgeted arm before any improvement claim",
    }

    Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps(report, indent=1))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
