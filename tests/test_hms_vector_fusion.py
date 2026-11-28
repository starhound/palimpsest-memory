"""Vector reranking after deterministic prefetch.

Historically this suite covered the RRF fusion of the HolographicMemory (HMS)
reranker with the vector ranking.  HMS was retired in 0.6.0: the HMS-specific
cases became fail-closed retirement checks (the selector is refused, no
fabricated hms_* metadata appears) and the authorisation/eligibility
assertions moved onto the native vector path, which is the only optional
ranker left.
"""
import hashlib
from contextlib import ExitStack
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from palimpsest.research import ResearchLayer
from palimpsest.retired import RetiredIntegration
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import remember_verified


class Batch:
    model_id = "local-test-model"
    dimension = 2
    normalized = True

    def __init__(self, vectors):
        self.vectors = tuple(vectors)


class Provider:
    model_id = "local-test-model"

    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return Batch([(1.0, 0.0) for _ in texts])


class HmsVectorFusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = Store(root / "memory.sqlite3")
        self.layer = ResearchLayer(self.store)
        self.layer.vector_provider = Provider()
        self.layer.vector_store = SQLiteVectorStore(str(root / "vectors.sqlite3"))
        self.addCleanup(self.layer.vector_store.close)
        self.verified("Casey is the LAN jump host.")
        self.store.remember("The garden needs watering.", "test")
        self.materialize()

    def verified(self, text, **kwargs):
        return remember_verified(self.store, text, "test", backend=self.layer.vector_store, **kwargs)

    def materialize(self):
        # Confirmed sources need explicit materialization through the configured
        # layer; retrieval never regenerates an invalidated vector on its own.
        self.assertEqual(self.layer.embed_current_memories()["status"], "embedded")
        self.layer.vector_provider.calls.clear()

    def test_incompatible_persisted_vectors_are_ignored_without_mutation(self):
        candidate=self.store.search("Casey jump",limit=1,resolve=False)[0]
        digest=hashlib.sha256(candidate["content"].encode()).hexdigest()
        self.layer.vector_store.upsert(candidate["id"],(0.0,1.0),{
            "content_sha256":digest,"model_id":"previous-model","dimension":2,
            "normalized":True,"namespace":self.store.namespace,"workspace":self.store.workspace})
        provider=self.layer.vector_provider
        provider.calls.clear()
        rows=self.layer.embedding_search("Casey jump",limit=1)
        # An invalidated/incompatible persisted vector fails closed before any provider call.
        self.assertEqual(provider.calls,[])
        self.assertEqual(rows[0]["retrieval_method"],"deterministic-fallback")
        self.assertNotIn("embedding_model", rows[0])
        _,metadata=self.layer.vector_store.get(candidate["id"])
        self.assertEqual(metadata["model_id"],"previous-model")

    def test_embedding_search_bounds_uncached_candidate_embeddings(self):
        for index in range(15):
            self.verified(f"Casey relay candidate {index}")
        provider=self.layer.vector_provider
        # Retrieval never embeds confirmed-but-unmaterialized candidates on the fly.
        rows=self.layer.embedding_search("Casey relay",limit=2)
        self.assertEqual(len(rows),2)
        self.assertTrue(all(row["retrieval_method"]=="deterministic-fallback" for row in rows))
        self.assertEqual(provider.calls,[])
        self.materialize()
        rows=self.layer.embedding_search("Casey relay",limit=2)
        self.assertEqual(len(rows),2)
        self.assertEqual(provider.calls,[["Casey relay"]])
        self.assertTrue(all(row["retrieval_method"]=="deterministic+vector-rerank" for row in rows))

    def test_embedding_search_uses_configured_vector_provider(self):
        # Provider behavior needs a supported candidate, not a shared-name hit.
        rows = self.layer.embedding_search("Casey and the jump host", limit=2)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["embedding_model"], "local-test-model")
        self.assertEqual(rows[0]["retrieval_method"], "deterministic+vector-rerank")
        self.assertTrue(self.layer.vector_provider.calls)

    def test_embedding_search_reuses_current_cached_vectors_without_writing_vector_store(self):
        vector_store = self.layer.vector_store
        with patch.object(vector_store, "upsert", wraps=vector_store.upsert) as upsert:
            self.layer.embedding_search("Casey and the jump host", limit=2)
        self.assertFalse(upsert.called)
        provider = self.layer.vector_provider
        provider.calls.clear()
        self.layer.embedding_search("Casey jump host", limit=2)
        self.assertEqual(provider.calls, [["Casey jump host"]])

    def test_unsupported_predicate_abstains_before_vector_provider(self):
        # A jump host alone does not establish that Casey is a relay. Keep the
        # old counterexample negative rather than inventing a global synonym.
        self.assertEqual(self.layer.embedding_search("Casey relay", limit=2), [])
        self.assertEqual(self.layer.vector_provider.calls, [])

    def test_repeated_query_reuses_validated_query_embedding(self):
        self.layer.embedding_search("Casey jump", limit=1)
        provider = self.layer.vector_provider
        provider.calls.clear()
        rows = self.layer.embedding_search("Casey jump", limit=1)
        self.assertTrue(rows)
        self.assertEqual(provider.calls, [])
        self.assertTrue(rows[0]["embedding_query_cache_hit"])

    def test_retired_hms_selector_is_refused_even_when_vector_provider_fails(self):
        class BrokenProvider:
            model_id = "local-test-model"
            def embed(self, texts): raise RuntimeError("embedding offline")
        self.layer.vector_provider=BrokenProvider()
        with patch.dict(os.environ,{"PALIMPSEST_MEMORY_BACKEND":"hms"}), \
             patch("subprocess.Popen",side_effect=AssertionError("no upstream worker")):
            with self.assertRaises(RetiredIntegration):
                self.layer.configured_hybrid_search("Casey jump",limit=2)
        health=self.layer.research_health()
        self.assertEqual(health["configured_memory_backend"],"deterministic")
        self.assertIn("hms",health["retired_backends"])

    def test_deterministic_fallback_when_the_vector_reranker_fails(self):
        class BrokenProvider:
            model_id = "local-test-model"
            def embed(self, texts): raise RuntimeError("embedding offline")
        self.layer.vector_provider=BrokenProvider()
        rows=self.layer.configured_hybrid_search("Casey jump",limit=2)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["retrieval_method"],"deterministic-fallback")

    def test_native_ranking_carries_no_fabricated_hms_metadata(self):
        rows=self.layer.configured_hybrid_search("Casey jump",limit=2)
        self.assertTrue(rows)
        self.assertTrue(all(row["retrieval_method"]=="deterministic+vector-rerank" for row in rows))
        self.assertTrue(all(not any(key.startswith("hms_") for key in row) for row in rows))
        self.assertTrue(all("rrf_score" not in row for row in rows))

    def test_vector_ranking_is_available_without_any_external_engine(self):
        with patch("subprocess.Popen",side_effect=AssertionError("no upstream worker")), \
             patch("socket.socket.connect",side_effect=AssertionError("no network")):
            rows=self.layer.configured_hybrid_search("Casey jump",limit=2)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["retrieval_method"],"deterministic+vector-rerank")
        self.assertEqual(rows[0]["embedding_model"],"local-test-model")

    def test_vector_rerank_preserves_relationship_metadata(self):
        with tempfile.TemporaryDirectory() as td, ExitStack() as resources:
            store = Store(Path(td) / "relation-vectors.sqlite3", namespace="eval", workspace="w")
            layer = ResearchLayer(store)
            layer.vector_store = SQLiteVectorStore(str(Path(td) / "vectors.sqlite3"))
            resources.callback(layer.vector_store.close)
            layer.vector_provider = Provider()
            remember_verified(store, "Atlas gateway owner is Mira", source="evaluation:fixture",
                              backend=layer.vector_store)
            remember_verified(store, "Mira belongs to Platform team", source="evaluation:fixture",
                              backend=layer.vector_store)
            self.assertEqual(layer.embed_current_memories()["status"], "embedded")
            rows = layer.embedding_search(
                "Who owns the Atlas gateway and which team is that owner in?", limit=8,
            )
        linked = next(row for row in rows if row["content"] == "Mira belongs to Platform team")
        self.assertEqual(linked["retrieval_path"], "entity-neighbor")
        self.assertEqual(linked["entity_bridge"], "Mira")
        self.assertEqual(linked["retrieval_metadata_version"], "retrieval-v2")

    def test_vector_no_signal_preserves_relationship_metadata(self):
        # Former HMS no-signal/positive variants: the vector path must keep the
        # typed-edge provenance whether or not it produces a positive signal.
        class ZeroProvider:
            model_id = "local-test-model"
            def __init__(self): self.calls=[]
            def embed(self, texts):
                self.calls.append(list(texts))
                return Batch([(0.0, 0.0) for _ in texts])
        with tempfile.TemporaryDirectory() as td, ExitStack() as resources:
            store = Store(Path(td) / "relation-nosignal.sqlite3", namespace="eval", workspace="w")
            layer = ResearchLayer(store)
            layer.vector_store = SQLiteVectorStore(str(Path(td) / "vectors.sqlite3"))
            resources.callback(layer.vector_store.close)
            layer.vector_provider = Provider()
            remember_verified(store, "Atlas gateway owner is Mira", source="evaluation:fixture", backend=layer.vector_store)
            remember_verified(store, "Mira belongs to Platform team", source="evaluation:fixture", backend=layer.vector_store)
            self.assertEqual(layer.embed_current_memories()["status"], "embedded")
            layer.vector_provider = ZeroProvider()
            rows = layer.embedding_search("Who owns the Atlas gateway and which team is that owner in?", limit=8)
        linked = next(row for row in rows if row["content"] == "Mira belongs to Platform team")
        self.assertEqual(linked["retrieval_path"], "entity-neighbor")
        self.assertEqual(linked["entity_bridge"], "Mira")
        self.assertEqual(linked["retrieval_metadata_version"], "retrieval-v2")
        self.assertEqual(linked["retrieval_method"], "deterministic-fallback")
        self.assertNotIn("embedding_rank", linked)
        self.assertTrue(rows)
        self.assertTrue(all(row["retrieval_method"] == "deterministic-fallback" for row in rows))
        self.assertTrue(all("embedding_rank" not in row and "embedding_score" not in row for row in rows))

    def test_vector_reranker_only_sees_authorized_prefetch_filtered_candidates(self):
        self.store = Store(Path(self.tmp.name) / "scoped.sqlite3")
        self.layer = ResearchLayer(self.store)
        root = Path(self.tmp.name)
        self.layer.vector_store = SQLiteVectorStore(str(root / "fusion-vectors.sqlite3"))
        self.addCleanup(self.layer.vector_store.close)
        a = self.verified("Casey relay alpha")
        b = self.verified("Casey relay beta")
        c = self.verified("Casey relay gamma")
        # Confirmed too, so visibility and category stay the only reasons they are filtered.
        hidden = self.verified("Casey relay secret", visibility="private",
                               owner_agent="someone-else", owner_deployment="other")
        operational = self.verified("Casey relay token rotation", category="operational")
        class RankedProvider:
            model_id = "local-test-model"
            def __init__(self): self.calls=[]
            def embed(self, texts):
                self.calls.append(list(texts))
                vectors=[]
                for text in texts:
                    vectors.append({"Casey relay": (1.0,0.0), "Casey relay alpha": (0.0,1.0),
                                    "Casey relay beta": (1.0,0.0), "Casey relay gamma": (0.5,0.8660254)}.get(text,(0.0,1.0)))
                return Batch(vectors)
        # Materialize through a seeding provider instance; the retrieval provider
        # below must only ever see the query and authorized, prefetch-filtered rows.
        self.layer.vector_provider=RankedProvider()
        self.materialize()
        self.layer.vector_provider=RankedProvider()
        principal=SimpleNamespace(workspace=self.store.workspace, agent="requester", deployment="test")
        expected={a["id"],b["id"],c["id"]}
        original_search=self.store.search
        original_rerank=self.layer._vector_rerank_candidates
        reranker_seen=[]
        def observed_rerank(query,candidates,*args,**kwargs):
            reranker_seen.extend(candidates)
            return original_rerank(query,candidates,*args,**kwargs)
        with patch.object(self.store,"search",wraps=original_search) as searched, \
             patch.object(self.layer,"_vector_rerank_candidates",side_effect=observed_rerank), \
             patch("subprocess.Popen",side_effect=AssertionError("no upstream worker")):
            rows=self.layer.configured_hybrid_search("Casey relay",limit=3,principal=principal,prefetch=True)
        self.assertEqual(searched.call_args.kwargs["principal"],principal)
        self.assertTrue(searched.call_args.kwargs["prefetch"])
        # The optional ranker only ever sees authorized, prefetch-filtered rows.
        self.assertEqual({row["id"] for row in reranker_seen},expected)
        self.assertNotIn(hidden["id"],[row["id"] for row in reranker_seen])
        self.assertNotIn(operational["id"],[row["id"] for row in reranker_seen])
        self.assertEqual({row["id"] for row in rows},expected)
        self.assertEqual(rows[0]["id"],b["id"])
        self.assertEqual(rows[0]["retrieval_method"],"deterministic+vector-rerank")
        self.assertEqual(rows[0]["embedding_model"],"local-test-model")
        self.assertEqual(rows[0]["embedding_dimension"],2)
        self.assertFalse(rows[0]["embedding_query_cache_hit"])
        self.assertTrue(all(not any(key.startswith("hms_") for key in row) for row in rows))
        self.assertTrue(all("secret" not in text and "token rotation" not in text
                            for batch in self.layer.vector_provider.calls for text in batch))


if __name__ == "__main__":
    unittest.main()
