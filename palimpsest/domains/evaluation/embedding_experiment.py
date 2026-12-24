"""Offline asynchronous embedding candidate experiment.

This module is deliberately sidecar-only: it produces versioned candidate scores and
never participates in authorization, scope, temporal validity, freshness, or reads.
"""
from __future__ import annotations
import hashlib, json, math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict
from pathlib import Path

MODEL_ID = "deterministic-hash-token-v1"
MODEL_VERSION = "1.0.0"
PROVENANCE = "local/offline;algorithm=sha256-token-sign"

@dataclass(frozen=True)
class EmbeddingMetadata:
    model_id: str = MODEL_ID
    model_version: str = MODEL_VERSION
    algorithm: str = PROVENANCE
    deterministic: bool = True

    def as_dict(self):
        return asdict(self)

class LocalEmbeddingSidecar:
    """Async candidate generator; it has no Store or authorization dependency."""
    metadata = EmbeddingMetadata()

    @staticmethod
    def _vector(text: str, dimensions: int = 64):
        values = [0.0] * dimensions
        for token in str(text).lower().split():
            digest = hashlib.sha256(token.encode()).digest()
            for i, byte in enumerate(digest):
                values[(byte + i) % dimensions] += 1.0 if byte & 1 else -1.0
        norm = math.sqrt(sum(x*x for x in values)) or 1.0
        return tuple(round(x / norm, 8) for x in values)

    def embed_candidates(self, candidates):
        """Return futures; input records are not mutated and no durable write occurs."""
        executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="palimpsest-embed")
        futures = [executor.submit(self._embed_one, dict(candidate)) for candidate in candidates]
        for future in futures:
            future.add_done_callback(lambda _: None)
        # Futures retain the executor until completion; callers await via result().
        return futures

    def _embed_one(self, candidate):
        content = candidate.get("content", "")
        if not isinstance(content, str):
            raise TypeError("candidate content must be text")
        return {"candidate_id": candidate.get("id"), "text": content,
                "vector": self._vector(content),
                "embedding": self.metadata.as_dict(), "provenance": PROVENANCE}

    def rank(self, query, candidates):
        q = self._vector(query)
        scored=[]
        for candidate in candidates:
            vector = candidate.get("vector") or self._vector(candidate.get("content", ""))
            score = sum(a*b for a,b in zip(q, vector))
            row = dict(candidate); row["embedding_score"] = round(score, 8); row["embedding"] = self.metadata.as_dict()
            scored.append(row)
        return sorted(scored, key=lambda r: (-r["embedding_score"], str(r.get("id", r.get("candidate_id", "")))))

def _metric(rows, k=5):
    relevant = [set(r.get("expected_ids", [])) for r in rows]
    found = [r.get("ranked_ids", [])[:k] for r in rows]
    hits = [next((i+1 for i,x in enumerate(ids) if x in exp), None) for ids,exp in zip(found,relevant)]
    return {"cases": len(rows), "recall_at_%d" % k: round(sum(bool(x) for x in hits)/len(rows), 3) if rows else 0.0,
            "mrr": round(sum(1/x if x else 0 for x in hits)/len(rows), 3) if rows else 0.0,
            "top1": round(sum(x == 1 for x in hits)/len(rows), 3) if rows else 0.0}

def run_embedding_experiment(corpus_path=None):
    """Compare baseline ranking with sidecar reranking on the held-out corpus."""
    from palimpsest.store import Store
    root = Path(corpus_path or Path(__file__).resolve().parents[3] / "evaluation" / "conversational_corpus.json")
    corpus = json.loads(root.read_text())
    sidecar = LocalEmbeddingSidecar()
    rows=[]
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        store=Store(Path(td)/"embedding.sqlite3", namespace="embedding-eval", workspace="hermes")
        ids={}
        for item in corpus["seed_memories"]:
            data=dict(item); expected=data.pop("id"); data.pop("provenance",None); data.pop("t_invalid",None)
            ids[expected]=store.remember(**data)["id"]
        for case in corpus["cases"]:
            candidates=store.search_hybrid(case["query"], limit=20, resolve=False)
            futures=sidecar.embed_candidates(candidates)
            embedded=[f.result() for f in futures]
            ranked=sidecar.rank(case["query"], embedded)
            rows.append({"case_id":case["id"], "expected_ids":[ids[x] for x in case.get("expected_ids",[]) if x in ids],
                         "baseline_ids":[x["id"] for x in candidates], "ranked_ids":[x.get("candidate_id") for x in ranked]})
    baseline=[dict(r, ranked_ids=r["baseline_ids"]) for r in rows]
    result={"runner_version":"1.0.0","model":sidecar.metadata.as_dict(),"corpus_version":corpus["version"],
            "baseline":_metric(baseline),"embedding_candidate_rerank":_metric(rows),
            "authoritative":"deterministic", "rows":rows}
    result["improved"] = result["embedding_candidate_rerank"]['mrr'] > result['baseline']['mrr']
    return result
