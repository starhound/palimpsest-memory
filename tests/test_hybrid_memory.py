import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.research import ResearchLayer
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import remember_verified

class Provider:
    model_id="test-model"
    def embed(self,texts):
        class B: pass
        b=B(); b.model_id=self.model_id; b.dimension=2; b.vectors=tuple((1.0,0.0) if "relay" in t.lower() or "casey" in t.lower() else (0.0,1.0) for t in texts); return b

class FailingProvider(Provider):
    def embed(self,texts): raise RuntimeError("offline")

class HybridTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.s=Store(Path(self.tmp.name)/"memory.sqlite3"); self.v=SQLiteVectorStore(str(Path(self.tmp.name)/"vectors.sqlite3")); self.r=ResearchLayer(self.s)
        self.addCleanup(self.v.close)
        remember_verified(self.s,"Casey is the LAN relay host.","test",backend=self.v)
        self.s.remember("The garden needs watering.","test")
        # Confirmed sources need explicit materialization before any vector rerank;
        # retrieval never regenerates an invalidated vector on its own.
        seed=ResearchLayer(self.s); seed.vector_provider=Provider(); seed.vector_store=self.v
        self.assertEqual(seed.embed_current_memories()["status"],"embedded")
    def test_hybrid_persists_versioned_vectors_and_reranks_candidates(self):
        rows=self.r.hybrid_search("relay host",Provider(),self.v,limit=2)
        self.assertEqual(rows[0]["content"],"Casey is the LAN relay host.")
        self.assertEqual(rows[0]["embedding_model"],"test-model")
        self.assertEqual(rows[0]["retrieval_method"],"deterministic+vector-rerank")
    def test_provider_failure_returns_deterministic_results(self):
        rows=self.r.hybrid_search("relay",FailingProvider(),self.v,limit=2)
        self.assertTrue(rows); self.assertEqual(rows[0]["retrieval_method"],"deterministic-fallback")
    def test_retrieval_distinguishes_unknown_trust_from_measured_trust(self):
        row=self.r.configured_hybrid_search("relay",limit=1)[0]
        self.assertEqual(row["trust"], 0.0)
        self.assertEqual(row["trust_evidence_count"], 0)
        with self.s._connection(write=True) as db:
            db.execute("INSERT INTO fact_trust(fact_id,trust,evidence_count,updated_at) VALUES(?,?,?,?)", (row["id"], .4, 2, "now"))
        measured=self.r.configured_hybrid_search("relay",limit=1)[0]
        self.assertEqual(measured["trust"], .4)
        self.assertEqual(measured["trust_evidence_count"], 2)
    def test_fallback_preserves_prefetch_scope_argument(self):
        calls=[]
        original=self.s.search
        def tracked(*args, **kwargs):
            calls.append(kwargs.copy())
            return original(*args, **kwargs)
        self.s.search=tracked
        self.r.vector_provider=None; self.r.vector_store=None
        rows=self.r.configured_hybrid_search("relay",limit=2,prefetch=True)
        self.assertTrue(rows)
        self.assertEqual(calls[-1].get("prefetch"), True)

    def test_retrieval_metadata_contract_is_versioned(self):
        row=self.r.configured_hybrid_search("relay",limit=1)[0]
        self.assertEqual(row["retrieval_metadata_version"], "retrieval-v1")

if __name__=="__main__": unittest.main()
