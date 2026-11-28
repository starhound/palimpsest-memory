"""Real MCP preserves experimental BSC result-list boundaries."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.client import LocalClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class BscMcpEnvelopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.local = LocalClient(
            Service(self.store), Identity("reader", "fixture", "global")
        )

    def mcp_call(self, name, arguments):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def exercise():
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.path),
                ],
                env={k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ},
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {
                        tool.name: tool for tool in (await session.list_tools()).tools
                    }
                    self.assertIn(name, tools)
                    self.assertTrue(tools[name].annotations.readOnlyHint)
                    result = await session.call_tool(name, arguments)
                    return result

        return asyncio.run(asyncio.wait_for(exercise(), timeout=30))

    def mcp_results(self, name, arguments):
        result = self.mcp_call(name, arguments)
        self.assertFalse(result.isError, result)
        self.assertEqual(len(result.content), 1, result)
        envelope = json.loads(result.content[0].text)
        self.assertEqual(set(envelope), {"results"})
        self.assertEqual(result.structuredContent, envelope)
        return envelope["results"]

    def test_association_multiple_candidate_score_pairs_preserve_structure(self):
        self.store.bsc_put_association("Cedar", "owner", "Mira", dimensions=256)
        candidates = ["Mira", "Other", "Unicode café"]
        expected = self.local.bsc_query_association(
            "Cedar", "owner", candidates, dimensions=256
        )
        self.assertEqual(len(expected), 3)
        self.assertEqual(expected[0], ("Mira", 1.0))
        actual = self.mcp_results(
            "memory_bsc_query_association",
            {
                "subject": "Cedar",
                "relation": "owner",
                "candidates": candidates,
                "dimensions": 256,
            },
        )
        self.assertEqual(actual, [list(row) for row in expected])

    def test_sequence_multiple_rows_preserve_list_and_row_metadata(self):
        self.store.bsc_put_sequence(["review", "approve"], dimensions=256)
        self.store.bsc_put_sequence(["review", "revise"], dimensions=256)
        expected = self.local.bsc_query_sequence(["review", "approve"], dimensions=256)
        self.assertEqual(len(expected), 2)
        self.assertEqual(expected[0]["score"], 1.0)
        actual = self.mcp_results(
            "memory_bsc_query_sequence",
            {
                "sequence": ["review", "approve"],
                "dimensions": 256,
            },
        )
        self.assertEqual(actual, expected)

    def test_empty_and_wrong_identity_reads_keep_explicit_empty_lists(self):
        self.store.bsc_put_association(
            "Cedar", "owner", "Mira", role="reviewer", dimensions=256
        )
        self.store.bsc_put_sequence(["review", "approve"], dimensions=256)
        cases = [
            (
                "memory_bsc_query_association",
                {
                    "subject": "Absent",
                    "relation": "owner",
                    "candidates": ["Mira"],
                    "dimensions": 256,
                },
            ),
            (
                "memory_bsc_query_association",
                {
                    "subject": "Cedar",
                    "relation": "owner",
                    "candidates": ["Mira"],
                    "dimensions": 256,
                },
            ),
            (
                "memory_bsc_query_association",
                {
                    "subject": "Cedar",
                    "relation": "owner",
                    "candidates": ["Mira"],
                    "role": "reviewer",
                    "dimensions": 8192,
                },
            ),
            (
                "memory_bsc_query_sequence",
                {"sequence": ["review", "approve"], "dimensions": 8192},
            ),
        ]
        for name, arguments in cases:
            with self.subTest(name=name, arguments=arguments):
                self.assertEqual(self.mcp_results(name, arguments), [])

    def test_invalid_or_scope_forging_arguments_remain_tool_errors(self):
        for name, arguments in (
            (
                "memory_bsc_query_association",
                {"subject": "Cedar", "relation": "owner", "candidates": []},
            ),
            (
                "memory_bsc_query_sequence",
                {"sequence": ["review"], "workspace": "foreign"},
            ),
        ):
            with self.subTest(name=name):
                result = self.mcp_call(name, arguments)
                self.assertTrue(result.isError)
                self.assertIsNone(result.structuredContent)

    def test_authenticated_http_and_local_keep_existing_list_contracts(self):
        import threading

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient

        self.store.bsc_put_association("Cedar", "owner", "Mira", dimensions=256)
        self.store.bsc_put_sequence(["review", "approve"], dimensions=256)
        server = serve(self.path, "127.0.0.1", 0, "synthetic-envelope-token")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "read-write"
            )
            remote = RemoteClient(
                f"http://127.0.0.1:{server.server_port}",
                credential["token"],
                self.local.identity,
            )
            local_association = self.local.bsc_query_association(
                "Cedar", "owner", ["Mira", "Other"], dimensions=256
            )
            remote_association = remote.bsc_query_association(
                "Cedar", "owner", ["Mira", "Other"], dimensions=256
            )
            self.assertIsInstance(local_association, list)
            self.assertEqual(
                remote_association, [list(row) for row in local_association]
            )
            self.assertEqual(
                remote.bsc_query_sequence(["review", "approve"], dimensions=256),
                self.local.bsc_query_sequence(["review", "approve"], dimensions=256),
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
