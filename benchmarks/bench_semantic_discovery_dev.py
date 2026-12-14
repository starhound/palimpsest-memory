"""Development calibration for the abstention threshold (NOT held-out evidence).

Synthetic dev corpus + paraphrase queries whose phrasing differs from the key
templates, plus negative controls (entities absent from the corpus). Used only to
choose one per-arm abstention threshold TAU (98th percentile of dev-negative top-1
scores) before the implementation is frozen. Numbers printed here are development
numbers from the same generator family as the invalidation fixture, so no claim
is made from them.
"""
from __future__ import annotations

import json
import sys

import numpy as np

from benchmarks import semantic_discovery as sd
from benchmarks.bench_semantic_discovery_invalidation import make_corpus
from benchmarks.bench_semantic_vs_sparse import cached_embeddings, model_digest

PARA = {"deadline": "{e}: by what day does it wrap up?", "budget": "what's the spending cap on {e}?",
        "owner": "who manages {e}?", "location": "where is {e} based?"}


def main() -> None:
    digest = model_digest()
    assert digest.startswith("0a109f422b47")
    docs = lambda t: cached_embeddings(t, "docs", "prefixed", digest)[0]
    qs = lambda t: cached_embeddings(t, "queries", "prefixed", digest)[0]
    corpus = make_corpus(400, seed=101)
    mem = [{"id": f"d{i}", "content": m["content"]} for i, m in enumerate(corpus)]
    pos = [(i, PARA[m[f]].format(e=m["entity"])) for i, m in enumerate(corpus) for f in ("f1", "f2")]
    neg_corpus = make_corpus(120, seed=202)
    known = {m["entity"] for m in corpus}
    neg = [PARA[f].format(e=m["entity"]) for m in neg_corpus if m["entity"] not in known for f in PARA][:100]
    out = {}
    for arm in ("predictive", "clause"):
        idx = sd.build_index(arm, mem, docs)
        pv, nv = qs([q for _, q in pos]), qs(neg)
        hit = sum(any(mid == f"d{i}" for mid, _ in idx.candidates(v, 5)) for (i, _), v in zip(pos, pv))
        ntop = np.array([idx.candidates(v, 1)[0][1] for v in nv])
        ptop = np.array([idx.candidates(v, 1)[0][1] for v in pv])
        tau = float(np.percentile(ntop, 98))
        out[arm] = {"dev_recall@5_no_abstain": round(hit / len(pos), 4), "tau": round(tau, 4),
                    "dev_neg_top1_p50": round(float(np.median(ntop)), 4),
                    "dev_pos_top1_p50": round(float(np.median(ptop)), 4),
                    "dev_neg_fp_at_tau": int((ntop > tau).sum()), "n_pos": len(pos), "n_neg": len(neg),
                    "bytes": idx.nbytes()}
    json.dump(out, sys.stdout, indent=1)


if __name__ == "__main__":
    main()
