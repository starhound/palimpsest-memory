"""Server-side projections of a fresh authorized bounded graph, not store paging."""

import unittest
from pathlib import Path

from tests import test_brain_map as fixtures
from tests.retention_fixtures import remember_verified


class ServerNeighborhoodTests(unittest.TestCase):
    setUp = fixtures.BrainMapTests.setUp
    graph = fixtures.BrainMapTests.graph

    def test_progressive_server_projection_keeps_only_original_connected_edges(self):
        for i in range(5):
            remember_verified(
                self.store, f"Cobalt linked item {i}", "fixture", entities=["Cobalt"]
            )
        source = self.graph(max_nodes=200, max_edges=400, max_bytes=50000)
        anchor = next(n["id"] for n in source["nodes"] if n["type"] == "entity")
        small = self.graph(anchor_node=anchor, neighborhood_nodes=2, max_bytes=50000)
        larger = self.graph(anchor_node=anchor, neighborhood_nodes=8, max_bytes=50000)
        self.assertEqual(len(small["nodes"]), 2)
        self.assertEqual(len(larger["nodes"]), 8)
        self.assertTrue(
            {n["id"] for n in small["nodes"]} <= {n["id"] for n in larger["nodes"]}
        )
        self.assertEqual(larger["neighborhood"]["version"], "server-neighborhood-v1")
        self.assertEqual(larger["neighborhood"]["anchor"], anchor)
        self.assertEqual(larger["neighborhood"]["source_nodes"], len(source["nodes"]))
        self.assertEqual(larger["neighborhood"]["status"], "available")
        self.assertFalse(larger["exhaustive"])
        ids = {n["id"] for n in larger["nodes"]}
        self.assertTrue(
            all(
                e in source["edges"] and e["source"] in ids and e["target"] in ids
                for e in larger["edges"]
            )
        )
        self.assertEqual(self.graph(), self.graph(), "default graph remains unchanged")

    def test_projection_rechecks_freshness_privacy_and_current_anchor(self):
        full = self.graph()
        anchor = next(n["id"] for n in full["nodes"] if n["type"] == "memory")
        positive = self.graph(anchor_node=anchor, neighborhood_nodes=2)
        self.assertEqual(positive["neighborhood"]["status"], "available")
        self.service.security.provision("bob", "test", "lab", token="synthetic-bob")
        bob = self.service.security.authenticate("synthetic-bob")
        foreign = self.service.dispatch(
            "brain_map",
            {"query": "Cobalt", "anchor_node": anchor, "neighborhood_nodes": 2},
            principal=bob,
        )
        missing = self.service.dispatch(
            "brain_map",
            {
                "query": "Cobalt",
                "anchor_node": "memory:" + "0" * 64,
                "neighborhood_nodes": 2,
            },
            principal=bob,
        )
        self.assertEqual(foreign, missing)
        self.assertEqual(foreign["nodes"], [])
        self.assertIsNone(foreign["neighborhood"]["anchor"])
        self.service.dispatch(
            "stale_revalidate",
            {"id": self.row["id"], "source_ref": "fixture", "source_hash": "0" * 64},
            principal=self.principal,
        )
        stale = self.graph(anchor_node=anchor, neighborhood_nodes=2)
        self.assertEqual(stale["nodes"], [])
        self.assertEqual(stale["neighborhood"]["status"], "unavailable")
        self.assertNotIn(anchor, str(stale))

    def test_direct_and_service_bounds_preserve_serialized_caps(self):
        import json

        from palimpsest.brain_map import brain_map

        for i in range(12):
            remember_verified(
                self.store,
                f"Cobalt dense {i}",
                "fixture",
                entities=[f"entity{j}" for j in range(12)],
            )
        out = self.graph(
            neighborhood_nodes=120, max_nodes=200, max_edges=400, max_bytes=50000
        )
        self.assertLessEqual(out["counts"]["nodes"], 120)
        self.assertLessEqual(out["counts"]["edges"], 240)
        self.assertGreater(out["counts"]["nodes"], 0)
        for bsc in (False, True):
            small = self.graph(neighborhood_nodes=2, include_bsc=bsc, max_bytes=1800)
            self.assertLessEqual(len(json.dumps(small).encode()), 1800)
            self.assertLessEqual(small["counts"]["nodes"], 2)
        # Current admitted ID shape, not raw memory IDs or caller-selected scope.
        for args in (
            {"neighborhood_nodes": True},
            {"neighborhood_nodes": 0},
            {"neighborhood_nodes": 121},
            {"anchor_node": "memory:" + "0" * 64},
            {"anchor_node": "sensitive synthetic text", "neighborhood_nodes": 2},
            {"neighborhood_nodes": 2, "include_activity": True},
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    brain_map(self.store, "Cobalt", principal=self.principal, **args)
                with self.assertRaises(ValueError):
                    self.graph(**args)
        self.assertNotIn("neighborhood", self.graph())
        with self.assertRaises(PermissionError):
            brain_map(self.store, "Cobalt", principal=None, neighborhood_nodes=2)

    def test_real_http_progressive_projection_and_authentication(self):
        import json
        import threading
        import time
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        from adapters.global_http import serve

        remember_verified(
            self.store,
            "Cobalt second reviewed project",
            "fixture",
            entities=["Cobalt"],
            owner_agent="alice",
            owner_deployment="test",
            visibility="private",
        )
        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "graph"}):
            server = serve(
                Path(self.tmp.name) / "graph.db", "127.0.0.1", 0, "", workspace="lab"
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        observations = []
        try:

            def call(args, token="synthetic-alice"):
                request = urllib.request.Request(
                    "http://127.0.0.1:" + str(server.server_port) + "/v1/dispatch",
                    data=json.dumps(
                        {"operation": "brain_map", "args": {"query": "Cobalt", **args}}
                    ).encode(),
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

            for token in (None, "synthetic-wrong"):
                self.assertEqual(call({"neighborhood_nodes": 2}, token)[0], 401)
            small = call({"neighborhood_nodes": 2})
            self.assertEqual(small[0], 200)
            anchor = small[1]["result"]["neighborhood"]["anchor"]
            for size in (2, 3, 4, 5, 6):
                start = time.monotonic()
                status, result = call(
                    {"neighborhood_nodes": size, "anchor_node": anchor}
                )
                observations.append(
                    {
                        "requested_nodes": size,
                        "elapsed_ms": (time.monotonic() - start) * 1000,
                        "returned_nodes": result.get("result", {})
                        .get("counts", {})
                        .get("nodes"),
                    }
                )
                self.assertEqual(status, 200, result)
                self.assertEqual(
                    result["result"],
                    self.graph(neighborhood_nodes=size, anchor_node=anchor),
                )
                self.assertLessEqual(result["result"]["counts"]["nodes"], size)
            self.assertEqual(
                call({"neighborhood_nodes": 2, "workspace": "foreign"})[0], 403
            )
            self.assertEqual(call({"neighborhood_nodes": True})[0], 400)
            self.assertEqual(
                call({"neighborhood_nodes": 2, "include_activity": True})[0], 400
            )
            deleted_anchor = next(
                n["id"]
                for n in self.graph()["nodes"]
                if n.get("memory_id") == self.row["id"]
            )
            self.service.dispatch(
                "forget", {"id": self.row["id"]}, principal=self.principal
            )
            status, deleted = call(
                {"neighborhood_nodes": 2, "anchor_node": deleted_anchor}
            )
            self.assertEqual(status, 200)
            self.assertEqual(deleted["result"]["nodes"], [])
            self.assertEqual(deleted["result"]["neighborhood"]["status"], "unavailable")
            self.assertNotIn(deleted_anchor, json.dumps(deleted))
            print("SERVER_NEIGHBORHOOD_HTTP_OBSERVATIONS", json.dumps(observations))
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()

    def test_actual_authenticated_mcp_registry_schema_and_progressive_calls(self):
        import asyncio
        import json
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

                    response = await rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {
                                "name": "neighborhood-contract",
                                "version": "1",
                            },
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    listed = await rpc("tools/list", {})
                    tool = next(
                        t
                        for t in listed.json()["result"]["tools"]
                        if t["name"] == "memory_brain_map"
                    )
                    self.assertEqual(
                        tool["inputSchema"]["properties"]["neighborhood_nodes"][
                            "anyOf"
                        ][0]["maximum"],
                        120,
                    )
                    self.assertTrue(tool["annotations"]["readOnlyHint"])
                    for size in (1, 2, 3):
                        args = {
                            "name": "memory_brain_map",
                            "arguments": {
                                "query": "Cobalt",
                                "neighborhood_nodes": size,
                            },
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
                            self.graph(neighborhood_nodes=size),
                        )
                    refused = await rpc(
                        "tools/call",
                        {
                            "name": "memory_brain_map",
                            "arguments": {
                                "query": "sensitive synthetic text",
                                "neighborhood_nodes": True,
                            },
                        },
                    )
                    self.assertTrue(refused.json()["result"]["isError"])

        with (
            patch.object(adapter, "_service", None),
            patch.object(adapter.mcp, "_session_manager", None),
            patch.object(adapter.mcp.settings, "stateless_http", False),
            patch.object(adapter.mcp.settings, "json_response", False),
        ):
            asyncio.run(exercise())

    def test_projection_caps_dense_original_edges_without_mutating_source(self):
        import copy

        from palimpsest.brain_map import _project_neighborhood

        # Synthetic bounded source isolates the 240-edge projection cap from
        # the independent production serialized-byte admission ceiling.
        nodes = [{"id": str(i), "type": "entity"} for i in range(120)]
        edges = [
            {
                "source": "0",
                "target": str(1 + i % 119),
                "relation": str(i),
                "basis": "recorded",
            }
            for i in range(400)
        ]
        source = {
            "nodes": nodes,
            "edges": edges,
            "truncated": False,
            "counts": {"nodes": 120, "edges": 400},
            "neighborhood": {},
        }
        before = copy.deepcopy(source)
        result = _project_neighborhood(source, "0", 120)
        self.assertEqual(result["counts"], {"nodes": 120, "edges": 240})
        self.assertEqual(result["edges"], edges[:240])
        self.assertEqual(source, before)
