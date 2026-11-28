"""Issue 20: canonical abstention and deterministic no-signal fallback.

0.6.0 retired the HolographicMemory (HMS) reranker.  The former
PALIMPSEST_MEMORY_BACKEND=hms branches of these tests are now a fail-closed
contract: the selector is refused explicitly, never silently served from the
native path, and the native vector path keeps the no-signal semantics.
"""
import os
import contextlib
import io
import json
import sys
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.retired import RetiredIntegration
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import remember_verified


class Provider:
    model_id = "abstention-stub"

    def __init__(self, score=0, broken=False):
        self.score = score
        self.broken = broken
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.broken:
            raise RuntimeError("stub provider offline")
        vectors = [(1.0, 0.0) if text == "Cedar backup" else
                   (self.score, (1 - self.score ** 2) ** .5) for text in texts]
        return SimpleNamespace(model_id=self.model_id, dimension=2, vectors=vectors)


class TypedAbstentionTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
                                     "REMOTE_GPU_EMBEDDING_URL": "",
                                     "PALIMPSEST_MEMORY_BACKEND": "deterministic",
                                     "LANGFUSE_ENABLED": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "memory.db", namespace="n", workspace="w",
                           freshness_policy={"version": "test", "rules": []})
        self.service = Service(self.store, require_principal=True)
        self.layer = self.service.research
        self.principal = Identity("reader", "test", "w")
        self.layer.vector_store = SQLiteVectorStore(str(Path(self.tmp.name) / "vectors.db"))
        self.addCleanup(self.layer.vector_store.close)
        self.fact("Cedar backup alpha")
        self.fact("Cedar backup beta")

    def fact(self, text, **values):
        # Confirm the synthetic source first so the mutations below are the only exclusion reason.
        fact = remember_verified(self.store, text, "fixture", t_valid="2000-01-01T00:00:00Z",
                                 backend=self.layer.vector_store)
        if values:
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                           (*values.values(), fact["id"]))
        return fact["id"]

    def ids(self, rows):
        return [row["id"] for row in rows]

    def test_vector_nonpositive_signal_preserves_authoritative_order(self):
        candidates = self.store.search("Cedar backup", principal=self.principal, resolve=False)
        # Deliberately reverse ties to distinguish authoritative order from ID order.
        candidates = list(reversed(candidates))
        for score in (0, -1):
            with self.subTest(score=score):
                self.layer._embedding_cache.clear()
                self.layer._query_embedding_cache.clear()
                # Explicitly materialize this score's vectors; retrieval never regenerates them.
                provider = Provider(score)
                self.layer.vector_provider = provider
                for ident in self.ids(candidates):
                    self.layer.vector_store.delete(ident)
                self.assertEqual(self.layer.embed_current_memories()["embedded"], 2)
                rows = self.layer._vector_rerank_candidates(
                    "Cedar backup", candidates, provider, self.layer.vector_store, 5)
                self.assertEqual(self.ids(rows), self.ids(candidates))
                self.assertTrue(all(r["retrieval_method"] == "deterministic-fallback" for r in rows))
                self.assertTrue(all(r["embedding_status"] == "no-positive-signal" for r in rows))
                self.assertTrue(all("embedding_score" not in r for r in rows))

    def test_hash_nonpositive_signal_preserves_authoritative_order(self):
        candidates = list(reversed(self.store.search("Cedar backup", resolve=False)))
        self.layer.vector_store = None
        self.layer.vector_provider = None
        with patch.object(self.store, "search", return_value=candidates), \
             patch.object(self.layer, "_vec", side_effect=lambda text: (1, 0) if text == "Cedar backup" else (0, 1)):
            rows = self.layer.embedding_search("Cedar backup")
        self.assertEqual(self.ids(rows), self.ids(candidates))
        self.assertTrue(all(r["retrieval_method"] == "deterministic-fallback" for r in rows))
        self.assertTrue(all(r["embedding_status"] == "no-positive-signal" for r in rows))

    def test_retired_hms_selector_is_refused_not_silently_fused(self):
        self.layer.vector_provider = Provider(0)
        self.assertEqual(self.layer.embed_current_memories()["embedded"], 2)
        self.layer.vector_provider.calls.clear()
        with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "hms"}), \
             patch("subprocess.Popen", side_effect=AssertionError("no upstream worker")):
            with self.assertRaises(RetiredIntegration) as refused:
                self.service.dispatch("search_hybrid", {"query": "Cedar backup"}, principal=self.principal)
            with self.assertRaises(RetiredIntegration):
                self.layer.configured_hybrid_search("Cedar backup", limit=2)
        self.assertIn("PALIMPSEST_MEMORY_BACKEND", str(refused.exception))
        self.assertEqual(self.layer.vector_provider.calls, [])
        # The native path answers once the retired selector is gone, and a
        # nonpositive vector signal still never promotes or fabricates a rerank.
        response = self.service.dispatch("search_hybrid", {"query": "Cedar backup"}, principal=self.principal)
        self.assertEqual(response["retrieval_status"], "supported")
        self.assertTrue(all(r["retrieval_method"] == "deterministic-fallback" for r in response["results"]))
        self.assertTrue(all(r["embedding_status"] == "no-positive-signal" for r in response["results"]))
        self.assertTrue(all("embedding_rank" not in r and "hms_rank" not in r and "hms_status" not in r
                            for r in response["results"]))

    def test_populated_store_unrelated_queries_have_same_canonical_abstention(self):
        for backend in ("deterministic", None):
            for provider in (None, Provider(0), Provider(1), Provider(broken=True)):
                self.layer.vector_provider = provider
                environment = {"PALIMPSEST_MEMORY_BACKEND": backend} if backend else {}
                with patch.dict(os.environ, environment, clear=False), \
                     patch("subprocess.Popen", side_effect=AssertionError("no candidates must not spawn anything")):
                    if backend is None:
                        os.environ.pop("PALIMPSEST_MEMORY_BACKEND", None)
                    for operation in ("search", "search_hybrid", "embedding_search"):
                        for query in ("quasar azimuth", "Cedar backup azimuth", "what is the?"):
                            with self.subTest(backend=backend, provider=provider, operation=operation, query=query):
                                response = self.service.dispatch(operation, {"query": query}, principal=self.principal)
                                self.assertEqual(response, {"results": [], "retrieval_status": "insufficient_evidence",
                                    "abstention_reason": "no_eligible_evidence", "retrieval_metadata_version": "retrieval-v2", "as_of": None})
                if provider:
                    self.assertEqual(provider.calls, [])
        self.assertEqual(self.store.search("quasar azimuth"), [])
        self.assertEqual(self.store.search_hybrid("quasar azimuth"), [])

    def test_fallback_filters_and_supported_recall_survive_no_signal_and_failures(self):
        mutations = ({"workspace": "foreign"}, {"namespace": "foreign"},
                     {"visibility": "private", "owner_agent": "other", "owner_deployment": "test"},
                     {"visibility": "agent", "owner_agent": "reader", "owner_deployment": "other"},
                     {"category": "operational"}, {"category": "secret"},
                     {"provenance_complete": 0}, {"support_score": .1},
                     {"t_valid": "2999-01-01T00:00:00Z"}, {"t_invalid": "2001-01-01T00:00:00Z"})
        for values in mutations:
            self.fact("Cedar backup excluded", **values)
        expired = self.fact("Cedar backup expired")
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (expired, "2001-01-01T00:00:00Z", "suppress"))
        args = {"query": "Cedar backup", "prefetch": True, "as_of": "2020-01-01T00:00:00Z"}
        expected = self.ids(self.store.search(principal=self.principal, resolve=False, **args))
        self.assertEqual(len(expected), 2)
        for provider in (Provider(0), Provider(broken=True)):
            self.layer.vector_provider = provider
            self.layer._embedding_cache.clear()
            self.layer._query_embedding_cache.clear()
            for operation in ("search_hybrid", "embedding_search"):
                with self.subTest(provider=provider, operation=operation):
                    response = self.service.dispatch(operation, args, principal=self.principal)
                    self.assertEqual(self.ids(response["results"]), expected)
                    self.assertEqual(response["retrieval_status"], "supported")
                    self.assertIsNone(response["abstention_reason"])
                    self.assertEqual(response["as_of"], args["as_of"])
                    self.assertTrue(all(r["retrieval_method"] == "deterministic-fallback" for r in response["results"]))
        # The retired reranker cannot be re-enabled to widen recall past the filters.
        with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "hms"}):
            with self.assertRaises(RetiredIntegration):
                self.service.dispatch("search_hybrid", args, principal=self.principal)

    def test_vector_no_signal_is_supported_deterministic_fallback_not_global_abstention(self):
        # Formerly asserted for the HMS reranker; the native vector path is the
        # only optional ranker left and must keep the same contract.
        candidates = self.store.search("Cedar backup", resolve=False)
        self.layer.vector_provider = Provider(0)
        self.assertEqual(self.layer.embed_current_memories()["embedded"], 2)
        for candidate_vector in ((0, 1), (-1, 0)):
            self.layer._embedding_cache.clear()
            self.layer._query_embedding_cache.clear()
            with patch.object(self.layer, "_vec", side_effect=lambda text, v=candidate_vector: (1, 0) if text == "Cedar backup" else v):
                response = self.service.dispatch("search_hybrid", {"query": "Cedar backup"}, principal=self.principal)
            self.assertEqual(self.ids(response["results"]), self.ids(candidates))
            self.assertEqual(response["retrieval_status"], "supported")
            self.assertTrue(all(r["embedding_status"] == "no-positive-signal" for r in response["results"]))
            self.assertTrue(all(r["retrieval_method"] == "deterministic-fallback" for r in response["results"]))

    def test_cli_and_mcp_wrappers_preserve_canonical_abstention(self):
        from palimpsest.cli import main
        from adapters import palimpsest_mcp
        args = {"query": "Cedar backup azimuth", "as_of": "2020-01-01T00:00:00Z"}
        expected = self.service.dispatch("search", args, principal=self.principal)
        stdout = io.StringIO()
        argv = ["palimpsest", "--db", self.store._path, "--namespace", "n", "--workspace", "w",
                "search", args["query"], "--as-of", args["as_of"]]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(stdout):
            main()
        self.assertEqual(json.loads(stdout.getvalue()), expected)
        scoped = SimpleNamespace(dispatch=lambda op, payload: self.service.dispatch(op, payload, principal=self.principal))
        self.layer.vector_provider = Provider(broken=True)
        with patch.object(palimpsest_mcp, "_service", scoped), \
             patch("subprocess.Popen", side_effect=AssertionError("no upstream worker")):
            for wrapper in (palimpsest_mcp.memory_search, palimpsest_mcp.memory_search_hybrid,
                            palimpsest_mcp.memory_embedding_search):
                self.assertEqual(wrapper(**args), expected)
        self.assertEqual(self.layer.vector_provider.calls, [])


if __name__ == "__main__":
    unittest.main()
