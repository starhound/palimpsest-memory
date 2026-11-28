"""Query-bound recorded graphs; graph populations never precede admission."""

import json
import hashlib
import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BrainMapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(
            Path(self.tmp.name) / "graph.db", namespace="graph", workspace="lab"
        )
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision(
            "alice", "test", "lab", "read-write", token="synthetic-alice"
        )
        self.principal = self.service.security.authenticate("synthetic-alice")
        self.row = remember_verified(
            self.store,
            "Cobalt atlas is a reviewed project.",
            "fixture",
            entities=["Cobalt"],
            owner_agent="alice",
            owner_deployment="test",
            visibility="private",
        )

    def graph(self, **args):
        return self.service.dispatch(
            "brain_map", {"query": "Cobalt", **args}, principal=self.principal
        )

    def test_lifecycle_labels_are_projected_only_after_retrieval_admission(self):
        node = next(n for n in self.graph()["nodes"] if n["type"] == "memory")
        self.assertEqual(
            node.get("lifecycle"),
            {
                "version": "memory-lifecycle-labels-v1",
                "status": "active",
                "provenance_status": "verified",
                "stale_status": "current",
                "conflict_status": None,
            },
        )
        self.assertNotIn(
            "lifecycle", next(n for n in self.graph()["nodes"] if n["type"] == "entity")
        )
        self.service.dispatch(
            "stale_revalidate",
            {
                "id": self.row["id"],
                "source_ref": "fixture",
                "source_hash": "0" * 64,
            },
            principal=self.principal,
        )
        self.assertEqual(
            self.graph()["nodes"],
            [],
            "do not widen graph admission to draw stale records",
        )
        inspected = self.service.dispatch(
            "inspect", {"id": self.row["id"]}, principal=self.principal
        )
        self.assertEqual(inspected["stale_status"], "unverifiable")

    def test_recorded_graph_has_stable_scoped_ids_without_neural_claims(self):
        out = self.graph()
        self.assertEqual(out["version"], "brain-map-v1")
        self.assertEqual(
            {n["type"] for n in out["nodes"]}, {"memory", "entity", "citation"}
        )
        self.assertEqual(out["counts"], {"nodes": 3, "edges": 2})
        self.assertTrue(all(e["basis"] == "recorded" for e in out["edges"]))
        self.assertEqual(out, self.graph())
        self.assertEqual(out["representations"]["experimental_bsc"], "unavailable")
        self.assertFalse(out["live_activity"])
        self.assertFalse(out["exhaustive"])
        ids = {n["id"] for n in out["nodes"]}
        self.assertTrue(
            all(e["source"] in ids and e["target"] in ids for e in out["edges"])
        )
        self.assertIn(self.row["id"], [n.get("memory_id") for n in out["nodes"]])
        self.assertNotIn("fixture", json.dumps(out))

    def test_graph_groups_fit_hard_budgets_without_dangling_edges(self):
        for i in range(5):
            remember_verified(
                self.store, f"Cobalt atlas item {i}", "fixture", entities=[f"node{i}"]
            )
        out = self.graph(limit=5, max_nodes=4, max_edges=2, max_bytes=1800)
        self.assertLessEqual(len(out["nodes"]), 4)
        self.assertLessEqual(len(out["edges"]), 2)
        self.assertLessEqual(len(json.dumps(out).encode()), 1800)
        self.assertTrue(out["truncated"])
        ids = {n["id"] for n in out["nodes"]}
        self.assertTrue(
            all(e["source"] in ids and e["target"] in ids for e in out["edges"])
        )
        for key, bad in [
            ("limit", 0),
            ("limit", 21),
            ("max_nodes", True),
            ("max_nodes", 201),
            ("max_edges", 401),
            ("max_bytes", 1799),
            ("max_bytes", 50001),
        ]:
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                self.graph(**{key: bad})

    def test_filtering_precedes_counts_and_edges_and_forget(self):
        self.service.security.provision("bob", "test", "lab", token="synthetic-bob")
        bob = self.service.security.authenticate("synthetic-bob")
        hidden = remember_verified(
            self.store,
            "Cobalt hidden project.",
            "fixture",
            entities=["Hidden"],
            visibility="private",
            owner_agent="bob",
            owner_deployment="test",
        )
        self.assertEqual(self.graph()["counts"], {"nodes": 3, "edges": 2})
        foreign = self.service.dispatch("brain_map", {"query": "Cobalt"}, principal=bob)
        self.assertEqual(
            [n["memory_id"] for n in foreign["nodes"] if n["type"] == "memory"],
            [hidden["id"]],
        )
        self.assertNotEqual(foreign["nodes"][0]["id"], self.graph()["nodes"][0]["id"])
        self.service.dispatch(
            "forget", {"id": self.row["id"]}, principal=self.principal
        )
        self.assertEqual(self.graph()["counts"], {"nodes": 0, "edges": 0})
        self.assertNotIn("Hidden", json.dumps(self.graph()))
        with self.assertRaises(PermissionError):
            self.service.dispatch("brain_map", {"query": "Cobalt"})
        with self.assertRaises(ValueError):
            self.graph(workspace="foreign")
        from dataclasses import replace

        with self.assertRaises(PermissionError):
            self.service.dispatch(
                "brain_map",
                {"query": "Cobalt"},
                principal=replace(self.principal, workspace="foreign"),
            )

    def test_real_authenticated_http_result_and_unauthenticated_refusal(self):
        import threading
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        from adapters.global_http import serve

        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "graph"}):
            server = serve(
                Path(self.tmp.name) / "graph.db", "127.0.0.1", 0, "", workspace="lab"
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def call(token, args):
                request = urllib.request.Request(
                    "http://127.0.0.1:" + str(server.server_port) + "/v1/dispatch",
                    data=json.dumps({"operation": "brain_map", "args": args}).encode(),
                    headers={
                        "Content-Type": "application/json",
                        **({"Authorization": "Bearer " + token} if token else {}),
                    },
                )
                try:
                    response = urllib.request.urlopen(request, timeout=5)
                except urllib.error.HTTPError as exc:
                    response = exc
                with response:
                    return response.status, json.load(response)

            self.assertEqual(call(None, {"query": "Cobalt"})[0], 401)
            status, out = call("synthetic-alice", {"query": "Cobalt"})
            self.assertEqual(status, 200)
            self.assertEqual(out["result"], self.graph())
            status, out = call(
                "synthetic-alice", {"query": "Cobalt", "include_bsc": True}
            )
            self.assertEqual(status, 200)
            self.assertEqual(out["result"], self.graph(include_bsc=True))
            self.assertEqual(
                call("synthetic-alice", {"query": "Cobalt", "include_bsc": 1})[0], 400
            )
            self.assertEqual(
                call("synthetic-alice", {"query": "Cobalt", "workspace": "foreign"})[0],
                403,
            )
            self.assertEqual(
                call("synthetic-alice", {"query": "unrelatedquasar"})[1]["result"][
                    "counts"
                ]["nodes"],
                0,
            )
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()

    def test_mcp_exposes_bounded_read_only_graph(self):
        import asyncio
        from unittest.mock import patch

        from adapters import palimpsest_mcp as adapter

        class Bound:
            def dispatch(inner, operation, args):
                return self.service.dispatch(operation, args, principal=self.principal)

        async def exercise():
            tools = await adapter.mcp.list_tools()
            tool = next((t for t in tools if t.name == "memory_brain_map"), None)
            self.assertIsNotNone(tool)
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertEqual(
                tool.inputSchema["properties"]["max_nodes"]["maximum"], 200
            )
            self.assertEqual(
                tool.inputSchema["properties"]["include_bsc"]["type"], "boolean"
            )
            response = await adapter.mcp.call_tool(
                "memory_brain_map", {"query": "Cobalt"}
            )
            text = response[0] if isinstance(response, tuple) else response
            self.assertEqual(json.loads(text[0].text), self.graph())

        with patch.object(adapter, "_service", Bound()):
            asyncio.run(exercise())

    def test_authenticated_mcp_initialize_list_call_uses_registry_principal(self):
        import asyncio
        from unittest.mock import patch

        import httpx

        from adapters import palimpsest_mcp as adapter
        from adapters import palimpsest_mcp_http as transport

        async def exercise():
            app = transport.create_app(self.service)
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://localhost:8000",
                ) as client:
                    headers = {
                        "Authorization": "Bearer synthetic-alice",
                        "Accept": "application/json, text/event-stream",
                        "MCP-Protocol-Version": "2025-03-26",
                    }

                    async def rpc(method, params, authorized=True):
                        return await client.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": method,
                                "params": params,
                            },
                            headers=headers
                            if authorized
                            else {"Accept": headers["Accept"]},
                        )

                    initialized = await rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "graph-contract", "version": "1"},
                        },
                    )
                    self.assertEqual(initialized.status_code, 200, initialized.text)
                    listed = await rpc("tools/list", {})
                    self.assertIn(
                        "memory_brain_map",
                        [t["name"] for t in listed.json()["result"]["tools"]],
                    )
                    args = {
                        "name": "memory_brain_map",
                        "arguments": {"query": "Cobalt", "include_bsc": True},
                    }
                    self.assertEqual(
                        (await rpc("tools/call", args, False)).status_code, 401
                    )
                    response = await rpc("tools/call", args)
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()["result"]
                    self.assertFalse(result.get("isError", False), response.text)
                    self.assertEqual(
                        json.loads(result["content"][0]["text"]),
                        self.graph(include_bsc=True),
                    )

        with (
            patch.object(adapter, "_service", None),
            patch.object(adapter.mcp, "_session_manager", None),
            patch.object(adapter.mcp.settings, "stateless_http", False),
            patch.object(adapter.mcp.settings, "json_response", False),
        ):
            asyncio.run(exercise())

    def test_legacy_and_unrelated_records_never_create_graph_populations(self):
        self.store.remember(
            "Cobalt unsupported claim", "legacy", entities=["HiddenLegacy"]
        )
        out = self.graph()
        self.assertEqual(out["counts"], {"nodes": 3, "edges": 2})
        self.assertNotIn("HiddenLegacy", json.dumps(out))
        self.assertEqual(
            self.graph(query="unrelatedquasar")["counts"], {"nodes": 0, "edges": 0}
        )

    def test_serialized_budget_charges_multibyte_entities(self):
        remember_verified(
            self.store, "Cobalt multibyte sample", "fixture", entities=['项目"' * 80]
        )
        out = self.graph(max_bytes=1800)
        self.assertLessEqual(len(json.dumps(out).encode("utf-8")), 1800)
        self.assertTrue(out["truncated"])

    def test_opt_in_bsc_is_actual_computed_representation_not_live_activity(self):
        from palimpsest.holographic import DEFAULT_DIMENSIONS, encode_text

        out = self.graph(include_bsc=True)
        bsc = [n for n in out["nodes"] if n["type"] == "experimental_bsc"]
        self.assertEqual(len(bsc), 1)
        node = bsc[0]
        self.assertEqual(node["dimensions"], DEFAULT_DIMENSIONS)
        self.assertEqual(node["encoding"], "bsc-encode-text-v1")
        self.assertEqual(
            node["vector_hex"], format(encode_text(self.row["content"]), "02048x")
        )
        self.assertEqual(
            node["content_sha256"],
            hashlib.sha256(self.row["content"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(node["basis"], "computed_on_request")
        self.assertFalse(node["retrieval_used"])
        self.assertFalse(out["live_activity"])
        self.assertEqual(out, self.graph(include_bsc=True))
        edge = next(e for e in out["edges"] if e["target"] == node["id"])
        self.assertEqual(edge["basis"], "computed_on_request")
        self.assertEqual(edge["relation"], "experimental_encoding")
        self.assertEqual(out["counts"], {"nodes": 4, "edges": 3})

    def test_opt_in_bsc_binds_exact_content_when_legacy_provenance_hash_is_missing(self):
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET provenance_hash=NULL WHERE id=?",
                (self.row["id"],),
            )

        out = self.graph(include_bsc=True)
        node = next(n for n in out["nodes"] if n["type"] == "experimental_bsc")
        self.assertEqual(
            node["content_sha256"],
            hashlib.sha256(self.row["content"].encode("utf-8")).hexdigest(),
        )

    def test_bsc_source_work_is_bounded_without_truncating_encoded_content(self):
        from unittest.mock import patch

        from palimpsest.holographic import encode_text

        long_row = remember_verified(self.store, "Cobalt " + "长" * 400, "fixture")
        with patch("palimpsest.holographic.encode_text", wraps=encode_text) as encoder:
            out = self.graph(include_bsc=True)
        self.assertTrue(
            all(len(c.args[0].encode("utf-8")) <= 1024 for c in encoder.call_args_list)
        )
        memory = next(n for n in out["nodes"] if n.get("memory_id") == long_row["id"])
        self.assertEqual(memory["bsc_status"], "source_limit")
        self.assertEqual(out["representations"]["source_max_bytes"], 1024)
        self.assertEqual(sum(n["type"] == "experimental_bsc" for n in out["nodes"]), 1)

    def test_bsc_never_runs_for_defaults_or_excluded_records(self):
        from unittest.mock import patch

        from palimpsest.holographic import encode_text

        remember_verified(
            self.store,
            "Cobalt foreign secret",
            "fixture",
            visibility="private",
            owner_agent="bob",
            owner_deployment="test",
        )
        self.store.remember("Cobalt legacy", "legacy")
        with patch("palimpsest.holographic.encode_text", wraps=encode_text) as encoder:
            self.graph()
            encoder.assert_not_called()
            out = self.graph(include_bsc=True)
            self.assertEqual(encoder.call_count, 1)
            self.assertEqual(encoder.call_args.args[0], self.row["content"])
            self.assertNotIn("foreign", json.dumps(out))
            self.service.dispatch(
                "forget", {"id": self.row["id"]}, principal=self.principal
            )
            encoder.reset_mock()
            self.assertEqual(
                self.graph(include_bsc=True)["counts"], {"nodes": 0, "edges": 0}
            )
            encoder.assert_not_called()

    def test_bsc_groups_respect_existing_serialized_and_node_edge_caps(self):
        for args in ({"max_nodes": 3}, {"max_edges": 2}, {"max_bytes": 1800}):
            with self.subTest(args=args):
                out = self.graph(include_bsc=True, **args)
                self.assertTrue(out["truncated"])
                self.assertEqual(out["counts"], {"nodes": 0, "edges": 0})
                self.assertLessEqual(
                    len(json.dumps(out).encode()), args.get("max_bytes", 12000)
                )
        for invalid in (None, 1, "true", []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.graph(include_bsc=invalid)
