"""Versioned policy-composition witnesses across real public boundaries."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import test_query_support
from tests.test_search_pagination_transports import _payload

MATRIX = Path(__file__).with_name("fixtures") / "search_policy_compositions_v1.json"
EXPANSION = {"version": "query-expansion-v1", "aliases": ["postgres-engine"]}


class PolicyCompositionCounterexampleTests(unittest.TestCase):
    remember = test_query_support.QuerySupportTests.remember

    def setUp(self):
        test_query_support.QuerySupportTests.setUp(self)
        from adapters.global_http import APIHandler, ThreadingHTTPServer

        self.token = "policy-composition-fixture-token"
        self.service.security.provision(
            "agent", "deploy", "w", "admin", token=self.token
        )
        self.principal = self.service.security.authenticate(self.token)
        handler = type(
            "PolicyCompositionHTTP",
            (APIHandler,),
            {"service": self.service, "security": self.service.security},
        )
        self.http_server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.http_thread = threading.Thread(
            target=self.http_server.serve_forever, daemon=True
        )
        self.http_thread.start()
        self.addCleanup(self.stop_http)

    def stop_http(self):
        self.http_server.shutdown()
        self.http_server.server_close()
        self.http_thread.join(5)

    def http(self, operation, args):
        request = Request(
            f"http://127.0.0.1:{self.http_server.server_port}/v1/dispatch",
            data=json.dumps({"operation": operation, "args": args}).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def mcp(self, name, args):
        from adapters import palimpsest_mcp as adapter

        original_dispatch = self.service.dispatch

        def scoped_dispatch(_, operation, values):
            return original_dispatch(operation, values, principal=self.principal)

        scoped = type("ScopedPolicyService", (), {"dispatch": scoped_dispatch})()

        async def call():
            return await adapter.mcp.call_tool(name, args)

        with patch.object(adapter, "_service", scoped):
            return _payload(asyncio.run(call()))

    def test_versioned_matrix_records_supported_and_refused_interactions(self):
        matrix = json.loads(MATRIX.read_text())
        self.assertEqual(matrix["version"], "search-policy-compositions-v1")
        by_id = {case["id"]: case for case in matrix["counterexamples"]}
        from palimpsest.search_capabilities import check_combination

        for case_id in (
            "expansion-and-typo",
            "relationship-and-interval",
            "page-and-expansion",
        ):
            case = by_id[case_id]
            decision = check_combination(case["operation"], case["features"])
            self.assertFalse(decision["structurally_supported"], case_id)
            expected_code = case["expected"].removeprefix("refuse_")
            self.assertEqual(decision["refusal_code"], expected_code, case_id)
        self.assertEqual(
            by_id["relationship-and-interval"]["expected"],
            "refuse_invalid_request",
        )
        self.assertEqual(
            by_id["context-negative-expansion"]["expected"], "supported_if_valid"
        )
        self.assertEqual(
            matrix["budget_case"]["transports"],
            ["service", "authenticated_http", "mcp", "cli"],
        )

    def test_protected_literal_negative_and_workspace_are_preserved_over_http_and_mcp(
        self,
    ):
        matrix = json.loads(MATRIX.read_text())
        quote_case, negative_case, scope_case = matrix["evidence_variants"]
        visible = self.remember(quote_case["evidence"])
        hidden = self.remember(negative_case["evidence"])
        foreign = self.remember(scope_case["evidence"])
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET workspace=? WHERE id=?",
                (scope_case["evidence_workspace"], foreign["id"]),
            )

        quote_query = quote_case["query"]
        for route in ("http", "mcp"):
            if route == "http":
                status, payload = self.http(
                    "search", {"query": quote_query, "expansion_policy": EXPANSION}
                )
                self.assertEqual(status, 200, payload)
                quoted_rows = payload["result"]["results"]
            else:
                quoted_rows = self.mcp(
                    "memory_search",
                    {"query": quote_query, "expansion_policy": EXPANSION},
                )["results"]
            self.assertEqual(quoted_rows, [], route)

            args = {
                "query": negative_case["query"],
                "expansion_policy": EXPANSION,
            }
            status, packet = (
                self.http(
                    "context_packet",
                    dict(args, negative=negative_case["negative"], budget=20000),
                )
                if route == "http"
                else (
                    200,
                    self.mcp(
                        "memory_context_packet",
                        dict(args, negative=negative_case["negative"], budget=20000),
                    ),
                )
            )
            self.assertEqual(status, 200)
            result = packet["result"] if route == "http" else packet
            self.assertTrue(result["abstained"], route)
            self.assertEqual(result["items"], [], route)
            self.assertNotIn(hidden["id"], json.dumps(result))

            positive_args = {
                "query": "Cedar postgres database",
                "expansion_policy": EXPANSION,
                "negative": negative_case["negative"],
                "as_of": "2025-01-01T00:00:00Z",
                "prefetch": True,
                "budget": 20000,
            }
            positive_packet = (
                self.http("context_packet", positive_args)[1]["result"]
                if route == "http"
                else self.mcp("memory_context_packet", positive_args)
            )
            self.assertIn(
                visible["id"], [row["id"] for row in positive_packet["items"]], route
            )

            search_args = {
                "query": scope_case["query"],
                "expansion_policy": EXPANSION,
            }
            search = (
                self.http("search", search_args)[1]["result"]["results"]
                if route == "http"
                else self.mcp("memory_search", search_args)["results"]
            )
            self.assertIn(visible["id"], [row["id"] for row in search], route)
            self.assertNotIn(foreign["id"], json.dumps(search), route)

    def test_refusal_and_relationship_work_budget_match_http_mcp_and_cli(self):
        records = [
            ("Atlas owner is Mira", ["Atlas", "Mira"]),
            ("Mira member of Platform", ["Mira", "Platform"]),
            ("Platform manager role is Dana", ["Platform", "Dana"]),
        ]
        for content, entities in records:
            self.remember(content, entities=entities)

        refusal = {
            "query": "Atlas owner manager role",
            "relationship_policy": {},
            "overlap_start": "2020-01-01T00:00:00Z",
        }
        status, body = self.http("search", refusal)
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["code"], "invalid_request")

        from mcp.server.fastmcp.exceptions import ToolError

        from adapters import palimpsest_mcp as adapter

        original_dispatch = self.service.dispatch

        def scoped_dispatch(_, operation, values):
            return original_dispatch(operation, values, principal=self.principal)

        scoped = type("ScopedPolicyService", (), {"dispatch": scoped_dispatch})()

        async def refused_mcp():
            return await adapter.mcp.call_tool("memory_search", refusal)

        with patch.object(adapter, "_service", scoped):
            with self.assertRaises(ToolError):
                asyncio.run(refused_mcp())

        cli_refusal = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.store._path),
                "--namespace",
                "n",
                "--workspace",
                "w",
                "search",
                "Atlas owner manager role",
                "--relationship-policy",
                "{}",
                "--overlap-start",
                "2020-01-01T00:00:00Z",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )
        self.assertNotEqual(cli_refusal.returncode, 0)
        self.assertIn("interval", cli_refusal.stderr.lower())

        budget_args = {
            "query": "Atlas owner manager role",
            "relationship_policy": {"max_hops": 2, "max_work": 1},
        }
        service_result = self.service.dispatch(
            "search", budget_args, principal=self.principal
        )
        status, http_body = self.http("search", budget_args)
        self.assertEqual(status, 200)
        mcp_result = self.mcp("memory_search", budget_args)
        cli_budget = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.store._path),
                "--namespace",
                "n",
                "--workspace",
                "w",
                "search",
                "Atlas owner manager role",
                "--relationship-policy",
                '{"max_hops":2,"max_work":1}',
            ],
            capture_output=True,
            text=True,
            timeout=10,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )
        self.assertEqual(cli_budget.returncode, 0, cli_budget.stderr)
        cli_result = json.loads(cli_budget.stdout)
        for result in (service_result, http_body["result"], mcp_result, cli_result):
            self.assertEqual(result["results"], [])
            self.assertTrue(result["relationship_retrieval"]["truncated"])


if __name__ == "__main__":
    unittest.main()
