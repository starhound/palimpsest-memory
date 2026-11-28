import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from pathlib import Path

# Load the adapter without installing or activating a Hermes runtime.
import importlib.util
import types
base = types.ModuleType("agent.memory_provider")
base.MemoryProvider = type("MemoryProvider", (), {})
base.RecallStatus = lambda provider, count: (provider, count)
agent = types.ModuleType("agent")
agent.memory_provider = base
with patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": base}):
    spec = importlib.util.spec_from_file_location("temporal_hermes_adapter", Path(__file__).parents[1] / "adapters/hermes.py")
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
PalimpsestProvider, TOOLS = adapter.PalimpsestProvider, adapter.TOOLS
from palimpsest.cli import build_parser, main as cli_main, payload_for
from palimpsest.service import Service
from palimpsest.store import Store


class TemporalExpiryParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend_env = patch.dict(os.environ, {"PALIMPSEST_MEMORY_BACKEND": "deterministic", "PALIMPSEST_EMBEDDING_ENABLED": "0", "REMOTE_GPU_EMBEDDING_URL": "", "LANGFUSE_ENABLED": "0"})
        self.backend_env.start()
        self.addCleanup(self.backend_env.stop)
        self.db_path = Path(self.tmp.name) / "memory.sqlite3"
        self.store = Store(self.db_path, namespace="n", workspace="w")
        self.service = Service(self.store)

    def _fact(self, text, **values):
        fact = self.store.remember(text, "test", category="general", t_valid=values.pop("t_valid", "2026-01-02T00:00:00Z"))
        self.store.provenance_repair(fact["id"], source_ref="tests/test_temporal_expiry_parity.py", user_confirmed=True)
        with self.store._connection(write=True) as db:
            assignments = ",".join(f"{key}=?" for key in values)
            if assignments:
                db.execute(f"UPDATE memories SET {assignments} WHERE id=?", (*values.values(), fact["id"]))
        return fact["id"]

    def test_validity_and_retention_boundaries_match_store_service_and_search_rerankers(self):
        fact_id = self._fact("archive record validity", t_invalid="2026-01-05T00:00:00Z")
        self.service.dispatch("set_retention", {"fact_id": fact_id, "expires_at": "2026-01-04T00:00:00Z", "policy": "suppress"})
        queries = [
            lambda date: self.store.search("archive record", as_of=date),
            lambda date: self.service.dispatch("search", {"query": "archive record", "as_of": date}),
            lambda date: self.service.dispatch("search_hybrid", {"query": "archive record", "as_of": date}),
            lambda date: self.service.dispatch("embedding_search", {"query": "archive record", "as_of": date}),
        ]
        for date, eligible in (("2026-01-01T00:00:00Z", False), ("2026-01-02T00:00:00Z", True), ("2026-01-03T00:00:00Z", True), ("2026-01-04T00:00:00Z", False), ("2026-01-05T00:00:00Z", False)):
            with self.subTest(as_of=date):
                outputs = [query(date) for query in queries]
                ids = [[row["id"] for row in outputs[0]]]
                ids.extend([[row["id"] for row in response["results"]] for response in outputs[1:]])
                self.assertTrue(all(result == ids[0] for result in ids))
                self.assertEqual(fact_id in ids[0], eligible)
                expected_status = "supported" if eligible else "insufficient_evidence"
                self.assertTrue(all(response["retrieval_status"] == expected_status for response in outputs[1:]))
                self.assertTrue(all(response["retrieval_metadata_version"] == "retrieval-v2" for response in outputs[1:]))
                self.assertTrue(all(response["as_of"] == date for response in outputs[1:]))

    def test_as_of_never_revives_deleted_or_permanently_ineligible_facts(self):
        valid_id = self._fact("archive record ordinary")
        deleted_id = self._fact("archive record deleted")
        self.store.forget(deleted_id)
        ineligible = []
        for category in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative"):
            fact = self.store.remember(f"archive record {category}", "test", category=category, t_valid="2026-01-02T00:00:00Z")
            ineligible.append(fact["id"])
        tombstoned_id = self._fact("archive record tombstoned")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='tombstoned' WHERE id=?", (tombstoned_id,))
        result = self.store.search("archive record", as_of="2026-01-03T00:00:00Z")
        ids = [row["id"] for row in result]
        self.assertIn(valid_id, ids)
        self.assertNotIn(deleted_id, ids)
        self.assertNotIn(tombstoned_id, ids)
        for fact_id in ineligible:
            self.assertNotIn(fact_id, ids)

    def test_cli_exposes_the_same_explicit_as_of_boundary(self):
        args = build_parser().parse_args(["search", "archive record", "--as-of", "2026-01-03T00:00:00Z"])
        self.assertEqual(payload_for(args)["as_of"], "2026-01-03T00:00:00Z")
        schemas = {tool["name"]: tool["parameters"]["properties"] for tool in TOOLS}
        self.assertIn("as_of", schemas["memory_search_hybrid"])
        self.assertIn("as_of", schemas["memory_embedding_search"])


    def _assert_temporal_contract(self, response, fact_id, as_of):
        expected_ids = [fact_id] if as_of in ("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z") else []
        self.assertEqual([row["id"] for row in response["results"]], expected_ids)
        supported = bool(expected_ids)
        self.assertEqual(response["retrieval_status"], "supported" if supported else "insufficient_evidence")
        self.assertEqual(response["abstention_reason"], None if supported else "no_eligible_evidence")
        self.assertEqual(response["retrieval_metadata_version"], "retrieval-v2")
        self.assertEqual(response["as_of"], as_of)

    def test_http_cli_and_hermes_provider_preserve_temporal_metadata(self):
        for category in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative"):
            self.store.remember("archive record excluded", "fixture", category=category, t_valid="2026-01-02T00:00:00Z")
        deleted = self._fact("archive record forgotten")
        self.store.forget(deleted)
        self._fact("archive record tombstoned", status="tombstoned")
        fact_id = self._fact("archive record valid", t_invalid="2026-01-05T00:00:00Z")
        self.service.dispatch("set_retention", {"fact_id": fact_id, "expires_at": "2026-01-04T00:00:00Z", "policy": "suppress"})

        from adapters.global_http import serve
        with patch.dict(os.environ, {"PALIMPSEST_NAMESPACE": "n"}):
            server = serve(self.db_path, "127.0.0.1", 0, "fixture-token", agent="test-agent", deployment="test-deployment", workspace="w")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        http_url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

        for headers, args, status in (({}, {"query": "archive record"}, 401),
                                      ({"Authorization": "Bearer fixture-token"}, {"query": "archive record", "namespace": "other"}, 403)):
            request = Request(http_url, data=json.dumps({"operation": "search", "args": args}).encode(),
                              headers=dict(headers, **{"Content-Type": "application/json"}))
            with self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=5)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()

        provider = PalimpsestProvider({})
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix("memory_"), args)

        for as_of in ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", "2026-01-04T00:00:00Z", "2026-01-05T00:00:00Z"):
            payload = {"query": "archive record", "limit": 5, "as_of": as_of}
            service_result = self.service.dispatch("search", payload)
            hybrid_result = self.service.dispatch("search_hybrid", payload)
            embedding_result = self.service.dispatch("embedding_search", payload)

            http_results = []
            for operation in ("search", "search_hybrid", "embedding_search"):
                request = Request(http_url, data=json.dumps({"operation": operation, "args": payload}).encode(),
                                  headers={"Authorization": "Bearer fixture-token", "Content-Type": "application/json"})
                with urlopen(request, timeout=5) as response:
                    http_results.append(json.loads(response.read())["result"])

            cli_stdout = io.StringIO()
            argv = ["palimpsest", "--db", str(self.db_path), "--namespace", "n", "--workspace", "w",
                    "search", "archive record", "--limit", "5", "--as-of", as_of]
            with patch.object(sys, "argv", argv), contextlib.redirect_stdout(cli_stdout):
                cli_main()
            cli_result = json.loads(cli_stdout.getvalue())

            hermes_results = [json.loads(provider.handle_tool_call(name, payload))
                              for name in ("memory_search_hybrid", "memory_embedding_search")]
            for response in (service_result, hybrid_result, embedding_result, *http_results, cli_result, *hermes_results):
                self._assert_temporal_contract(response, fact_id, as_of)

    def test_mcp_search_tools_preserve_temporal_metadata(self):
        try:
            from adapters import palimpsest_mcp
        except ModuleNotFoundError as exc:
            if exc.name != "mcp":
                raise
            self.skipTest("optional MCP SDK is unavailable")
        for category in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative"):
            self.store.remember("archive record excluded", "fixture", category=category, t_valid="2026-01-02T00:00:00Z")
        deleted = self._fact("archive record forgotten")
        self.store.forget(deleted)
        self._fact("archive record tombstoned", status="tombstoned")
        fact_id = self._fact("archive record valid", t_invalid="2026-01-05T00:00:00Z")
        self.service.dispatch("set_retention", {"fact_id": fact_id, "expires_at": "2026-01-04T00:00:00Z", "policy": "suppress"})
        previous = palimpsest_mcp._service
        palimpsest_mcp._service = self.service
        try:
            for as_of in ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", "2026-01-04T00:00:00Z", "2026-01-05T00:00:00Z"):
                responses = (
                    palimpsest_mcp.memory_search("archive record", as_of=as_of),
                    palimpsest_mcp.memory_search_hybrid("archive record", as_of=as_of),
                    palimpsest_mcp.memory_embedding_search("archive record", as_of=as_of),
                )
                for response in responses:
                    self._assert_temporal_contract(response, fact_id, as_of)
        finally:
            palimpsest_mcp._service = previous


    def test_current_reads_apply_both_validity_bounds_before_ranking(self):
        valid = self._fact("archive record ordinary", t_valid="2000-01-01T00:00:00Z")
        self._fact("archive record future", t_valid="2999-01-01T00:00:00Z")
        self._fact("archive record ended", t_valid="2000-01-01T00:00:00Z", t_invalid="2001-01-01T00:00:00Z")
        expired = self._fact("archive record expired", t_valid="2000-01-01T00:00:00Z")
        self.service.dispatch("set_retention", {"fact_id": expired, "expires_at": "2001-01-01T00:00:00Z"})
        for prefetch in (False, True):
            for name in ("search", "search_hybrid", "embedding_search"):
                with self.subTest(operation=name, prefetch=prefetch):
                    rows = self.service.dispatch(name, {"query": "archive record", "prefetch": prefetch})["results"]
                    self.assertEqual([row["id"] for row in rows], [valid])

    def test_as_of_compares_instants_not_timestamp_spellings(self):
        fact_id = self._fact("archive record timezone", t_valid="2026-01-02T02:00:00+02:00", t_invalid="2026-01-03T02:00:00+02:00")
        for when, expected in (("2026-01-02T00:00:00Z", True), ("2026-01-02T02:00:00+0200", True),
                               ("2026-01-03T00:00:00Z", False), ("2026-01-02T23:00:00-01:00", False)):
            for name in ("search", "search_hybrid", "embedding_search"):
                with self.subTest(as_of=when, operation=name):
                    rows = self.service.dispatch(name, {"query": "archive record", "as_of": when})["results"]
                    self.assertEqual([row["id"] for row in rows], [fact_id] if expected else [])

    def test_entity_neighbor_obeys_current_validity_and_retention(self):
        owner = self.store.remember("Atlas gateway owner is Mira", "fixture", t_valid="2000-01-01T00:00:00Z")
        neighbor = self.store.remember("Mira belongs to Platform team", "fixture", t_valid="2999-01-01T00:00:00Z")
        for fact in (owner, neighbor):
            self.store.provenance_repair(fact["id"], source_ref="tests/test_temporal_expiry_parity.py", user_confirmed=True)
        query = "Who owns the Atlas gateway and which team is that owner in?"
        def ids():
            return [row["id"] for row in self.store.search(query, limit=8, resolve=False)]
        self.assertEqual(ids(), [owner["id"]])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_valid=? WHERE id=?", ("2000-01-01T00:00:00Z", neighbor["id"]))
        self.assertIn(neighbor["id"], ids())
        self.service.dispatch("set_retention", {"fact_id": neighbor["id"], "expires_at": "2001-01-01T00:00:00Z"})
        self.assertEqual(ids(), [owner["id"]])

    def test_store_alone_initializes_retention_and_does_not_mutate_on_reads(self):
        store = Store(Path(self.tmp.name) / "store-only.sqlite3", namespace="n", workspace="w")
        fact = store.remember("archive record ordinary", "fixture", t_valid="2000-01-01T00:00:00Z")
        with store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (fact["id"], "2001-01-01T00:00:00Z", "delete"))
        with store._connection() as db:
            before = list(db.iterdump())
        self.assertEqual(store.search("archive record"), [])
        self.assertEqual(store.search_hybrid("archive record"), [])
        with store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_retention_and_permanent_exclusions_happen_before_limit(self):
        valid = self._fact("archive record ordinary")
        for i in range(4):
            expired = self._fact("archive record " * (i + 2))
            self.service.dispatch("set_retention", {"fact_id": expired, "expires_at": "2026-01-02T00:00:00Z"})
        self.assertEqual([row["id"] for row in self.store.search("archive record", limit=1, as_of="2026-01-03T00:00:00Z")], [valid])

    def test_provider_prefetch_suppresses_current_expired_and_deleted_content(self):
        valid = self._fact("archive record ordinary", t_valid="2000-01-01T00:00:00Z")
        expired = self._fact("archive record expired", t_valid="2000-01-01T00:00:00Z")
        deleted = self._fact("archive record deleted", t_valid="2000-01-01T00:00:00Z")
        self.service.dispatch("set_retention", {"fact_id": expired, "expires_at": "2001-01-01T00:00:00Z"})
        self.store.forget(deleted)
        provider = PalimpsestProvider({})
        provider._ready = True
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix("memory_"), args)
        context = provider.prefetch("archive record")
        self.assertIn(valid, context)
        self.assertIn("archive record ordinary", context)
        self.assertNotIn("archive record expired", context)
        self.assertNotIn("archive record deleted", context)


    def test_validity_end_without_retention_is_exclusive(self):
        fact_id = self._fact("archive record validity", t_invalid="2026-01-04T00:00:00Z")
        for when, expected in (("2026-01-01T00:00:00Z", False), ("2026-01-02T00:00:00Z", True),
                               ("2026-01-03T23:59:59Z", True), ("2026-01-04T00:00:00Z", False)):
            for name in ("search", "search_hybrid", "embedding_search"):
                with self.subTest(as_of=when, operation=name):
                    rows = self.service.dispatch(name, {"query": "archive record", "as_of": when})["results"]
                    self.assertEqual([row["id"] for row in rows], [fact_id] if expected else [])

    def test_compact_stored_offsets_and_malformed_retention_fail_closed(self):
        fact_id = self._fact(
            "archive record compact", t_valid="2026-01-02T02:00:00+0200")
        rows = self.store.search("archive record", as_of="2026-01-02T00:00:00Z")
        self.assertEqual([row["id"] for row in rows], [fact_id])
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (fact_id, "invalid-legacy-expiry", "delete"))
        self.assertEqual(self.store.search("archive record", as_of="2026-01-02T00:00:00Z"), [])


if __name__ == "__main__":
    unittest.main()
