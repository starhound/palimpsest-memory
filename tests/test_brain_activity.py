"""Short-lived current graph-read receipts, not a retained activity stream."""

import json
import time
import unittest

from contracts.operations import REGISTRY
from tests import test_brain_map as fixtures
from tests.retention_fixtures import remember_verified


class BrainActivityTests(unittest.TestCase):
    setUp = fixtures.BrainMapTests.setUp
    graph = fixtures.BrainMapTests.graph

    def test_opt_in_receipt_reports_only_selected_visible_nodes(self):
        self.assertIn("include_activity", REGISTRY["brain_map"].args)
        self.assertNotIn("activity", self.graph())
        before = time.time()
        out = self.graph(include_activity=True)
        activity = out["activity"]
        self.assertEqual(activity["version"], "graph-activity-v1")
        self.assertEqual(activity["retention"], "response_only")
        self.assertFalse(activity["stream"])
        (event,) = activity["events"]
        self.assertEqual(event["operation_class"], "graph_read")
        self.assertEqual(event["phase"], "selected_for_response")
        self.assertFalse(event["mutation_committed"])
        self.assertFalse(event["retrieval_path"])
        self.assertEqual(event["node_ids"], [n["id"] for n in out["nodes"]])
        self.assertRegex(event["id"], r"^[0-9a-f]{32}$")
        self.assertGreaterEqual(event["occurred_at"], before)
        self.assertLessEqual(event["occurred_at"], time.time())
        self.assertEqual(event["expires_at"] - event["occurred_at"], 10)
        self.assertEqual(
            set(event),
            {
                "id",
                "operation_class",
                "phase",
                "node_ids",
                "occurred_at",
                "expires_at",
                "mutation_committed",
                "retrieval_path",
            },
        )
        self.assertNotIn("Cobalt", json.dumps(activity))
        self.assertNotIn(self.row["id"], json.dumps(activity))
        self.assertFalse(out["live_activity"])

    def test_receipts_fit_whole_result_budget_without_hidden_or_dangling_ids(self):
        for i in range(4):
            remember_verified(
                self.store,
                f"Cobalt atlas visible item {i}",
                "fixture",
                entities=[f"Cobalt{i}"],
            )
        budget = len(json.dumps(self.graph()).encode())
        self.assertGreaterEqual(budget, 1800)
        out = self.graph(include_activity=True, max_bytes=budget)
        self.assertLessEqual(len(json.dumps(out).encode()), budget)
        for event in out["activity"]["events"]:
            self.assertEqual(event["node_ids"], [n["id"] for n in out["nodes"]])
        self.assertEqual(bool(out["activity"]["events"]), bool(out["nodes"]))

    def test_receipt_failure_cannot_break_the_graph_read(self):
        from unittest.mock import patch

        expected = self.graph()
        with patch(
            "palimpsest.brain_map.uuid.uuid4",
            side_effect=RuntimeError("synthetic sink failure"),
        ):
            out = self.graph(include_activity=True)
        self.assertEqual(out.pop("activity")["events"], [])
        self.assertEqual(out, expected)

    def test_invalid_opt_in_and_excluded_nodes_never_emit_receipts(self):
        for bad in (None, 1, "true", []):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.graph(include_activity=bad)
        remember_verified(
            self.store,
            "Cobalt hidden item",
            "fixture",
            visibility="private",
            owner_agent="bob",
            owner_deployment="test",
        )
        visible = self.graph(include_activity=True)
        (event,) = visible["activity"]["events"]
        self.assertEqual(len(event["node_ids"]), 3)
        self.assertNotEqual(
            event["id"],
            self.graph(include_activity=True)["activity"]["events"][0]["id"],
        )
        self.assertEqual(
            self.graph(query="unrelatedquasar", include_activity=True)["activity"][
                "events"
            ],
            [],
        )
        self.service.dispatch(
            "forget", {"id": self.row["id"]}, principal=self.principal
        )
        self.assertEqual(self.graph(include_activity=True)["activity"]["events"], [])

    def test_real_http_opt_in_and_revoked_credential_refusal(self):
        import threading
        import urllib.error
        import urllib.request
        from unittest.mock import patch

        from adapters.global_http import serve

        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "graph"}):
            server = serve(self.store._path, "127.0.0.1", 0, "", workspace="lab")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)

        def cleanup():
            server.shutdown()
            thread.join(3)

        self.addCleanup(cleanup)

        def call(token, args):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/v1/dispatch",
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

        args = {"query": "Cobalt", "include_activity": True}
        self.assertEqual(call(None, args)[0], 401)
        status, body = call("synthetic-alice", args)
        self.assertEqual(status, 200, body)
        graph = body["result"]
        (event,) = graph["activity"]["events"]
        self.assertEqual(event["node_ids"], [n["id"] for n in graph["nodes"]])
        self.assertEqual(
            call("synthetic-alice", dict(args, include_activity=1))[0], 400
        )
        self.assertEqual(
            call("synthetic-alice", dict(args, workspace="foreign"))[0], 403
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE principals SET revoked_at='2026-10-31T00:00:00Z' WHERE agent='alice'"
            )
        status, body = call("synthetic-alice", args)
        self.assertEqual(status, 401, body)
        self.assertNotIn(event["id"], json.dumps(body))

    def test_authenticated_mcp_exposes_and_executes_receipt_opt_in(self):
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

                    async def rpc(method, params):
                        return await client.post(
                            "/mcp",
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": method,
                                "params": params,
                            },
                            headers=headers,
                        )

                    response = await rpc(
                        "initialize",
                        {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "activity-contract", "version": "1"},
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    response = await rpc("tools/list", {})
                    tool = next(
                        t
                        for t in response.json()["result"]["tools"]
                        if t["name"] == "memory_brain_map"
                    )
                    self.assertEqual(
                        tool["inputSchema"]["properties"]["include_activity"]["type"],
                        "boolean",
                    )
                    response = await rpc(
                        "tools/call",
                        {
                            "name": "memory_brain_map",
                            "arguments": {"query": "Cobalt", "include_activity": True},
                        },
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()["result"]
                    self.assertFalse(result.get("isError", False), response.text)
                    graph = json.loads(result["content"][0]["text"])
                    (event,) = graph["activity"]["events"]
                    self.assertEqual(
                        event["node_ids"], [n["id"] for n in graph["nodes"]]
                    )

        with (
            patch.object(adapter, "_service", None),
            patch.object(adapter.mcp, "_session_manager", None),
            patch.object(adapter.mcp.settings, "stateless_http", False),
            patch.object(adapter.mcp.settings, "json_response", False),
        ):
            asyncio.run(exercise())
