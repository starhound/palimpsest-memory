"""Issue 21: citations are canonical evidence handles, not raw source strings."""
import json
import os
import contextlib
import io
import sys
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen

from palimpsest.identity import Identity
from palimpsest.retired import RetiredIntegration
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.test_hermes_provider_isolation import load_provider
from tests.test_typed_abstention import Provider


class PrefetchCitationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
            "REMOTE_GPU_EMBEDDING_URL": "", "PALIMPSEST_MEMORY_BACKEND": "deterministic",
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
        self.first = self.fact("Cedar backup alpha")
        self.second = self.fact("Cedar backup beta")
        self.args = {"query": "Cedar backup", "prefetch": True}

    def fact(self, text, **values):
        fact = self.store.remember(text, "PRIVATE_SOURCE_SENTINEL https://user:password@example.test/?token=secret",
                                   t_valid="2000-01-01T00:00:00Z")
        # Repair only disposable fixture evidence BEFORE exclusion overrides,
        # preserving provenance_complete=0 and other security-negative cases.
        self.store.provenance_repair(fact['id'], user_confirmed=True,
                                     source_ref='synthetic citation evidence')
        if values:
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                           (*values.values(), fact["id"]))
        return fact

    def response(self, operation="search_hybrid", **args):
        return self.service.dispatch(operation, {**self.args, **args}, principal=self.principal)

    def provider(self, response, budget=6000):
        provider = load_provider().PalimpsestProvider({"prefetch_max_bytes": budget})
        provider._ready = True
        provider._call = lambda *a, **k: response
        return provider

    def assert_citations(self, response, expected):
        self.assertEqual({r["id"]: r["citation"] for r in response["results"]}, expected)
        context = self.provider(json.loads(json.dumps(response))).prefetch("Cedar backup")
        for citation in expected.values():
            self.assertIn(json.dumps(citation, ensure_ascii=False, separators=(",", ":"), sort_keys=True), context)
        self.assertNotIn("PRIVATE_SOURCE_SENTINEL", context)
        self.assertNotIn("password", context)

    def test_canonical_handles_survive_all_rankers_and_serialization(self):
        baseline = self.response("search")
        expected = {r["id"]: r["citation"] for r in baseline["results"]}
        self.assertEqual(set(expected), {self.first["id"], self.second["id"]})
        for ident, citation in expected.items():
            self.assertEqual(citation["revision_id"], ident)
            self.assertEqual(citation["fact_id"], ident)
            self.assertEqual(citation["source"], {"operation": "inspect", "id": ident})
        self.assert_citations(baseline, expected)
        self.assert_citations(self.response(), expected)
        self.assert_citations(self.response("embedding_search"), expected)
        with patch.object(self.layer, "_vec", return_value=(0, 0)):
            self.assert_citations(self.response("embedding_search"), expected)
        for score in (0, 1):
            for broken in (False, True):
                self.layer.vector_provider = Provider(score, broken=broken)
                self.layer._embedding_cache.clear()
                self.layer._query_embedding_cache.clear()
                with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "deterministic"}), \
                     patch("subprocess.Popen", side_effect=AssertionError("no upstream worker")):
                    self.assert_citations(self.response(), expected)
                    self.assert_citations(self.response("embedding_search"), expected)
        # The retired HMS reranker (0.6.0) cannot be selected to produce differently-shaped citations.
        with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "hms"}):
            with self.assertRaises(RetiredIntegration):
                self.response()

    def test_scope_redaction_permanent_and_temporal_exclusions(self):
        excluded = []
        for values in ({"workspace": "foreign"}, {"namespace": "foreign"},
            {"visibility": "private", "owner_agent": "other", "owner_deployment": "test"},
            {"visibility": "agent", "owner_agent": "reader", "owner_deployment": "other"},
            *({"category": c} for c in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative", "operational")),
            {"status": "tombstoned"}, {"provenance_complete": 0}, {"support_score": .1},
            {"t_valid": "2999-01-01T00:00:00Z"}, {"t_invalid": "2001-01-01T00:00:00Z"}):
            excluded.append(self.fact("Cedar backup EXCLUDED_SENTINEL", **values)["id"])
        expired = self.fact("Cedar backup EXCLUDED_SENTINEL")
        excluded.append(expired["id"])
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (expired["id"], "2001-01-01T00:00:00Z", "suppress"))
        for provider in (None, Provider(0), Provider(1), Provider(broken=True)):
            self.layer.vector_provider = provider
            self.layer._embedding_cache.clear()
            self.layer._query_embedding_cache.clear()
            with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "deterministic"}), \
                 patch("subprocess.Popen", side_effect=AssertionError("no upstream worker")):
                for operation in ("search", "search_hybrid", "embedding_search"):
                    response = self.response(operation, as_of="2020-01-01T00:00:00Z", limit=20)
                    context = self.provider(response).prefetch("Cedar backup")
                    self.assertEqual({r["id"] for r in response["results"]}, {self.first["id"], self.second["id"]})
                    self.assertNotIn("EXCLUDED_SENTINEL", context)
                    for ident in excluded:
                        self.assertNotIn(ident, context)
            if provider and not provider.broken:
                self.assertNotIn("EXCLUDED_SENTINEL", json.dumps(provider.calls))
        # A retired engine selector is refused before any exclusion could be bypassed.
        with patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "hms"}):
            with self.assertRaises(RetiredIntegration):
                self.response("search_hybrid", as_of="2020-01-01T00:00:00Z", limit=20)

    def test_revision_lineage_is_stable_and_historical(self):
        old = self.first
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id=?", ("2000-01-01T00:00:00Z", old["id"]))
        new = self.store.correct(old["id"], "Cedar backup revised", "PRIVATE_SOURCE_SENTINEL",
                                 t_valid="2010-01-01T00:00:00Z", principal=self.principal)
        self.store.provenance_repair(new['id'], user_confirmed=True,
                                     source_ref='synthetic correction evidence')
        before = {r["id"]: r for r in self.response(as_of="2005-01-01T00:00:00Z")["results"]}
        after = {r["id"]: r for r in self.response(as_of="2020-01-01T00:00:00Z")["results"]}
        self.assertEqual(before[old["id"]]["citation"]["fact_id"], old["id"])
        self.assertEqual(after[new["id"]]["citation"]["fact_id"], old["id"])
        self.assertEqual(after[new["id"]]["citation"]["revision_id"], new["id"])
        self.assertNotIn(old["id"], after)
        repeated = {r["id"]: r for r in self.response(as_of="2020-01-01T00:00:00Z")["results"]}
        self.assertEqual(after[new["id"]]["citation"], repeated[new["id"]]["citation"])

    def test_raw_provenance_is_not_reflected_even_when_token_shaped(self):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_ref=?,provenance_hash=?,provenance_version=?",
                       ("SECRET_TOKEN", "a" * 64, "SECRET_VERSION"))
        response = self.response()
        context = self.provider(response).prefetch("Cedar backup")
        for raw in ("SECRET_TOKEN", "a" * 64, "SECRET_VERSION", "PRIVATE_SOURCE_SENTINEL"):
            self.assertNotIn(raw, context)
        for row in response["results"]:
            self.assertEqual(row["citation"]["source"]["id"], row["id"])

    def test_context_packet_and_attribution_retain_canonical_citations(self):
        expected = {r["id"]: r["citation"] for r in self.response()["results"]}
        attribution = self.service.dispatch("retrieval_attribution", {"query": "Cedar backup"}, principal=self.principal)
        self.assertEqual({r["id"]: r["citation"] for r in attribution["attributions"]}, expected)
        packet = self.service.dispatch("context_packet", {"query": "Cedar backup", "budget": 20000}, principal=self.principal)
        self.assertEqual({r["id"]: r["citation"] for r in packet["items"]}, expected)

    def test_utf8_budget_counts_whole_citations_and_escapes_records(self):
        response = self.response()
        response["results"][0]["content"] = "界\n\"quoted\"" * 8
        response["results"] = [response["results"][0]] * 2 + response["results"][1:]
        full = self.provider(response).prefetch("Cedar backup")
        for budget in (256, 512, len(full.encode("utf-8")) - 1, len(full.encode("utf-8"))):
            provider = self.provider(response, budget)
            context = provider.prefetch("Cedar backup")
            self.assertLessEqual(len(context.encode("utf-8")), budget)
            self.assertEqual(context.count("- ["), provider.recall_status()[1])
            for row in response["results"]:
                if row["id"] in context:
                    self.assertIn(json.dumps(row["citation"], ensure_ascii=False, separators=(",", ":"), sort_keys=True), context)
        self.assertEqual(full.count("[" + response["results"][0]["id"] + "]"), 1)

    def test_cli_mcp_http_and_text_wrapped_provider_preserve_citations(self):
        from adapters import palimpsest_mcp
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        from palimpsest.cli import main
        # Explicitly verified fixture provenance stays constant when CLI opens
        # its own Store (legacy initialization may otherwise normalize status).
        for fact in (self.first, self.second):
            self.store.provenance_repair(fact["id"], user_confirmed=True, principal=self.principal)
        expected = {r["id"]: r["citation"] for r in self.response()["results"]}
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["palimpsest", "--db", str(Path(self.tmp.name) / "memory.db"),
                "--namespace", "n", "--workspace", "w", "search", "Cedar backup"]), contextlib.redirect_stdout(stdout):
            main()
        self.assert_citations(json.loads(stdout.getvalue()), expected)
        scoped = SimpleNamespace(dispatch=lambda op, args: self.service.dispatch(op, args, principal=self.principal))
        with patch.object(palimpsest_mcp, "_service", scoped):
            for wrapper in (palimpsest_mcp.memory_search, palimpsest_mcp.memory_search_hybrid,
                            palimpsest_mcp.memory_embedding_search):
                response = wrapper(query="Cedar backup")
                self.assert_citations(response, expected)
                provider = load_provider().PalimpsestProvider()
                provider._ready = True
                provider._rpc = lambda *a, **k: {"content": [{"type": "text", "text": json.dumps(response)}]}
                self.assertEqual(provider._call("memory_search_hybrid", self.args), response)
                for citation in expected.values():
                    self.assertIn(json.dumps(citation, separators=(",", ":"), sort_keys=True), provider.prefetch("Cedar backup"))
        handler = type("CitationHandler", (APIHandler,), {"service": self.service, "security": self.service.security})
        self.service.security.provision("reader", "test", "w", "admin", token="citation-test-only")
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = Request("http://127.0.0.1:%s/v1/dispatch" % server.server_port,
                data=json.dumps({"operation": "search_hybrid", "args": self.args}).encode(),
                headers={"Authorization": "Bearer citation-test-only", "Content-Type": "application/json"})
            with urlopen(request, timeout=5) as response:
                self.assert_citations(json.load(response)["result"], expected)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_provider_rejects_untrusted_extra_reference_fields(self):
        response = self.response()
        response["results"][0]["citation"]["source"]["raw"] = "SECRET_REFERENCE"
        context = self.provider(response).prefetch("Cedar backup")
        self.assertNotIn("SECRET_REFERENCE", context)
        self.assertNotIn(response["results"][0]["id"], context)
        self.assertIn(response["results"][1]["id"], context)


if __name__ == "__main__":
    unittest.main()
