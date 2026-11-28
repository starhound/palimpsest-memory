"""Native BSC must run through the actual public hybrid boundary."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class NativeHmsFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "REMOTE_GPU_EMBEDDING_URL": "",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3")
        self.service = Service(self.store)
        self.service.research.vector_provider = None
        self.service.research.vector_store = None
        self.fact = remember_verified(
            self.store, "Cedar backup uses encrypted snapshots", "fixture"
        )

    def test_public_hybrid_runs_native_bsc_without_provider(self):
        with patch.object(
            holographic, "encode_text", wraps=holographic.encode_text
        ) as encoded:
            result = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})
        self.assertTrue(result["results"])
        self.assertGreater(encoded.call_count, 1, "public retrieval bypassed BSC")
        row = result["results"][0]
        self.assertEqual(row["native_hms_version"], "native-hms-v1")
        self.assertEqual(row["native_hms_status"], "scored")
        self.assertEqual(row["bsc_dimensions"], 8192)
        expected = holographic.similarity(
            holographic.encode_text("Cedar backup"),
            holographic.encode_text(row["content"]),
        )
        self.assertEqual(row["bsc_similarity"], round(expected, 8))
        self.assertEqual(row["id"], self.fact["id"])

    def test_native_ranker_changes_public_order_not_just_labels(self):
        remember_verified(self.store, "Cedar backup uses mirrored snapshots", "fixture")
        # Equal lexical input isolates the real BSC contribution, not authority.
        candidates = self.store.search("Cedar backup", limit=20, resolve=False)
        self.assertGreaterEqual(len(candidates), 2)
        for row in candidates:
            row["score"] = 1.0
            row["entities"] = []
        with (
            patch.object(self.store, "search", return_value=candidates),
            patch.object(holographic, "similarity", side_effect=[-1.0, 1.0]),
        ):
            result = self.service.dispatch(
                "search_hybrid", {"query": "Cedar backup", "limit": 2}
            )
        self.assertEqual(result["results"][0]["id"], candidates[1]["id"])
        self.assertEqual(
            {r["id"] for r in result["results"]}, {r["id"] for r in candidates}
        )

    def test_query_and_duplicate_text_are_encoded_once_per_call(self):
        from palimpsest.native_hms import score_candidates

        rows = [{"id": str(i), "content": "Cedar backup snapshot"} for i in range(8)]
        with patch.object(
            holographic, "encode_text", wraps=holographic.encode_text
        ) as encoded:
            out = score_candidates("Cedar backup", rows)
        self.assertEqual(encoded.call_count, 2)
        self.assertEqual(len(out), 8)
        self.assertNotIn("bsc_similarity", rows[0])

    def test_budget_refusal_is_all_or_nothing_before_encoding(self):
        from palimpsest.native_hms import score_candidates

        cases = [
            ([{"id": "x", "content": "a" * 4097}], "q"),
            ([{"id": str(i), "content": "short"} for i in range(201)], "q"),
            ([{"id": str(i), "content": "x" * 4096} for i in range(8)], "q"),
            ([{"id": "x", "content": "short"}], "q" * 4097),
        ]
        for rows, query in cases:
            with self.subTest(count=len(rows), query_length=len(query)):
                with patch.object(
                    holographic,
                    "encode_text",
                    side_effect=AssertionError("budget not enforced"),
                ) as encoded:
                    out = score_candidates(query, rows)
                self.assertFalse(encoded.called)
                self.assertEqual([r["id"] for r in out], [r["id"] for r in rows])
                self.assertTrue(
                    all(r["native_hms_status"] == "budget-exceeded" for r in out)
                )
                self.assertTrue(all("bsc_similarity" not in r for r in out))

    def test_core_failure_preserves_lexical_order_without_fake_scores(self):
        candidates = self.store.search("Cedar backup", resolve=False)
        with patch.object(
            holographic, "encode_text", side_effect=RuntimeError("private error text")
        ):
            result = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})
        rows = result["results"]
        self.assertEqual([r["id"] for r in rows], [r["id"] for r in candidates])
        self.assertTrue(all(r["native_hms_status"] == "unavailable" for r in rows))
        self.assertTrue(
            all("bsc_similarity" not in r and "holo_score" not in r for r in rows)
        )
        self.assertNotIn("private error text", str(result))

    def test_unrelated_query_abstains_before_native_encoding(self):
        with patch.object(
            holographic,
            "encode_text",
            side_effect=AssertionError("unsupported evidence scored"),
        ) as encoded:
            result = self.service.dispatch(
                "search_hybrid", {"query": "Cedar password for bank account"}
            )
        self.assertEqual(result["results"], [])
        self.assertEqual(result["retrieval_status"], "insufficient_evidence")
        self.assertFalse(encoded.called)

    def test_public_prefetch_filters_private_and_operational_before_bsc(self):
        from types import SimpleNamespace

        hidden = remember_verified(
            self.store,
            "Cedar backup private archive",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        operational = remember_verified(
            self.store,
            "Cedar backup operational command",
            "fixture",
            category="operational",
        )
        principal = SimpleNamespace(
            workspace=self.store.workspace, agent="reader", deployment="test"
        )
        with patch.object(
            holographic, "encode_text", wraps=holographic.encode_text
        ) as encoded:
            rows = self.service.dispatch(
                "search_hybrid",
                {"query": "Cedar backup", "prefetch": True},
                principal=principal,
            )["results"]
        texts = [call.args[0] for call in encoded.call_args_list]
        self.assertNotIn(hidden["content"], texts)
        self.assertNotIn(operational["content"], texts)
        self.assertEqual([r["id"] for r in rows], [self.fact["id"]])

    def test_forget_during_native_encoding_is_rechecked(self):
        original = holographic.encode_text
        forgotten = []

        def during(text, *args, **kwargs):
            if not forgotten:
                self.store.forget(self.fact["id"])
                forgotten.append(True)
            return original(text, *args, **kwargs)

        with patch.object(holographic, "encode_text", side_effect=during):
            rows = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})[
                "results"
            ]
        self.assertTrue(forgotten)
        self.assertEqual(rows, [])

    def test_optional_provider_failure_keeps_native_core(self):
        class Broken:
            model_id = "unavailable-test"

            def embed(self, texts):
                raise RuntimeError("offline")

        from palimpsest.vector_store import SQLiteVectorStore

        backend = SQLiteVectorStore(str(Path(self.tmp.name) / "vectors.db"))
        self.addCleanup(backend.close)
        self.service.research.vector_provider = Broken()
        self.service.research.vector_store = backend
        result = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})
        self.assertTrue(result["results"])
        self.assertTrue(
            all(r["native_hms_status"] == "scored" for r in result["results"])
        )
        self.assertTrue(
            all(
                r["retrieval_method"] == "deterministic-fallback"
                for r in result["results"]
            )
        )

    def test_policy_requests_do_not_silently_use_native_rerank(self):
        with patch.object(
            holographic, "encode_text", side_effect=AssertionError("policy reranked")
        ):
            rows = self.service.dispatch(
                "search_hybrid",
                {
                    "query": "Cedar backup",
                    "overlap_start": "2000-01-01T00:00:00Z",
                    "overlap_end": "2100-01-01T00:00:00Z",
                },
            )["results"]
        self.assertTrue(rows)
        self.assertTrue(all("native_hms_version" not in r for r in rows))

    def test_health_declares_executable_native_contract_not_import_claim(self):
        health = self.service.dispatch("health", {})
        native = health["native_hms"]
        self.assertEqual(native["version"], "native-hms-v1")
        self.assertEqual(native["representation"], "binary-spatter-code")
        self.assertEqual(native["authority"], "eligible-sqlite-evidence")
        self.assertFalse(native["learned_semantics"])
        self.assertFalse(native["persistent_vectors"])
        self.assertEqual(native["max_total_characters"], 32768)

    def test_expiry_during_core_scoring_is_rechecked(self):
        original = holographic.encode_text
        changed = []

        def during(text, *args, **kwargs):
            if not changed:
                self.service.research.set_retention(
                    self.fact["id"], "2000-01-01T00:00:00Z"
                )
                changed.append(True)
            return original(text, *args, **kwargs)

        with patch.object(holographic, "encode_text", side_effect=during):
            rows = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})[
                "results"
            ]
        self.assertTrue(changed)
        self.assertEqual(rows, [])

    def test_core_scores_survive_positive_vector_rerank(self):
        from palimpsest.vector_store import SQLiteVectorStore
        from tests.test_hms_vector_fusion import Provider

        backend = SQLiteVectorStore(str(Path(self.tmp.name) / "positive.db"))
        self.addCleanup(backend.close)
        self.store = Store(Path(self.tmp.name) / "positive-memory.db")
        remember_verified(
            self.store,
            "Cedar backup uses encrypted snapshots",
            "fixture",
            backend=backend,
        )
        self.service = Service(self.store)
        self.service.research.vector_provider = Provider()
        self.service.research.vector_store = backend
        self.assertEqual(
            self.service.research.embed_current_memories()["status"], "embedded"
        )
        rows = self.service.dispatch("search_hybrid", {"query": "Cedar backup"})[
            "results"
        ]
        self.assertTrue(rows)
        self.assertTrue(
            all(r["retrieval_method"] == "deterministic+vector-rerank" for r in rows)
        )
        self.assertTrue(all(r["native_hms_status"] == "scored" for r in rows))
        self.assertTrue(all("bsc_similarity" in r for r in rows))

    def test_authenticated_http_client_receives_actual_native_scores(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        server = serve(
            Path(self.tmp.name) / "http.db", "127.0.0.1", 0, "synthetic-hms-token"
        )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(url + "/v1/health", timeout=5):
                    self.fail("unauthenticated native health admitted")
            except HTTPError as exc:
                self.assertEqual(exc.code, 401)
                exc.close()
            client = RemoteClient(
                url, "synthetic-hms-token", Identity("codex", "remote", "global")
            )
            fact = client.remember(
                "Cedar backup uses encrypted snapshots", "synthetic:http"
            )
            repair = client._request(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            self.assertTrue(repair["repair_applied"])
            response = client._request("search_hybrid", {"query": "Cedar backup"})
            self.assertEqual(response["results"][0]["id"], fact["id"])
            self.assertEqual(response["results"][0]["native_hms_status"], "scored")
            self.assertIn("bsc_similarity", response["results"][0])
            self.assertEqual(
                client._request("search_hybrid", {"query": "Cedar banking password"})[
                    "results"
                ],
                [],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
