"""Exact experimental BSC projection identity; no source-recall claim."""

import tempfile
import threading
import unittest
from pathlib import Path

from palimpsest.client import LocalClient, RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class BscQueryIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.identity = Identity("reader", "fixture", "global")
        self.local = LocalClient(Service(self.store), self.identity)

    def remote(self):
        from adapters.global_http import serve

        server = serve(self.path, "127.0.0.1", 0, "synthetic-query-token")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.addCleanup(cleanup)
        credential = server.RequestHandlerClass.security.provision(
            "reader", "fixture", "global", "read-write"
        )
        return RemoteClient(
            f"http://127.0.0.1:{server.server_port}", credential["token"], self.identity
        )

    def test_association_requires_exact_role(self):
        self.store.bsc_put_association("sky", "color", "red", role="secondary")
        for client in (self.store, self.local, self.remote()):
            with self.subTest(client=type(client).__name__):
                self.assertEqual(
                    client.bsc_query_association(
                        "sky", "color", ["blue", "red"], role="primary"
                    ),
                    [],
                )
                self.assertEqual(
                    client.bsc_query_association("sky", "color", ["blue", "red"]), []
                )
                exact = client.bsc_query_association(
                    "sky", "color", ["blue", "red"], role="secondary"
                )
                self.assertEqual(list(exact[0]), ["red", 1.0])

    def test_association_requires_exact_dimension(self):
        self.store.bsc_put_association("sky", "color", "blue", dimensions=256)
        for client in (self.store, self.local, self.remote()):
            with self.subTest(client=type(client).__name__):
                self.assertEqual(
                    client.bsc_query_association(
                        "sky", "color", ["blue", "red"], dimensions=8192
                    ),
                    [],
                )
                exact = client.bsc_query_association(
                    "sky", "color", ["blue", "red"], dimensions=256
                )
                self.assertEqual(list(exact[0]), ["blue", 1.0])

    def test_sequence_requires_exact_dimension(self):
        saved = self.store.bsc_put_sequence(["review", "approve"], dimensions=256)
        for client in (self.store, self.local, self.remote()):
            with self.subTest(client=type(client).__name__):
                self.assertEqual(
                    client.bsc_query_sequence(["review", "approve"], dimensions=8192),
                    [],
                )
                exact = client.bsc_query_sequence(["review", "approve"], dimensions=256)
                self.assertEqual(len(exact), 1)
                self.assertEqual(exact[0]["id"], saved["id"])
                self.assertEqual(exact[0]["score"], 1.0)

    def test_empty_expired_invalidated_and_foreign_associations_abstain(self):
        reader = self.remote()
        for client in (self.store, self.local, reader):
            self.assertEqual(client.bsc_query_association("sky", "color", ["blue"]), [])
        self.store.bsc_put_association(
            "sky", "color", "expired", expires_at="2000-01-01T00:00:00Z"
        )
        invalidated = self.store.bsc_put_association("sky", "color", "invalidated")
        self.store.bsc_invalidate_projection(projection_id=invalidated["id"])
        for options in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            foreign = Store(self.path, **options)
            foreign.bsc_put_association("sky", "color", "foreign")
        for client in (self.store, self.local, reader):
            self.assertEqual(
                client.bsc_query_association(
                    "sky", "color", ["expired", "invalidated", "foreign"]
                ),
                [],
            )

    def test_mixed_dimensions_and_roles_preserve_exact_scores(self):
        for dimensions in (256, 8192):
            for role in (None, "primary", "secondary"):
                self.store.bsc_put_association(
                    "sky", "color", "blue", role=role, dimensions=dimensions
                )
            self.store.bsc_put_sequence(["review", "approve"], dimensions=dimensions)
        for client in (self.store, self.local, self.remote()):
            for dimensions in (256, 8192):
                for role in (None, "primary", "secondary"):
                    exact = client.bsc_query_association(
                        "sky", "color", ["blue"], role=role, dimensions=dimensions
                    )
                    self.assertEqual([list(row) for row in exact], [["blue", 1.0]])
                sequence = client.bsc_query_sequence(
                    ["review", "approve"], dimensions=dimensions
                )
                self.assertEqual(len(sequence), 1)
                self.assertEqual(sequence[0]["score"], 1.0)

    def test_remote_query_authentication_and_scope_refusal(self):
        from urllib.error import HTTPError

        reader = self.remote()
        for client, status in (
            (RemoteClient(reader.endpoint, "wrong", self.identity), 401),
            (
                RemoteClient(
                    reader.endpoint,
                    reader.token,
                    Identity("reader", "fixture", "foreign"),
                ),
                403,
            ),
        ):
            for call in (
                lambda client=client: client.bsc_query_association(
                    "sky", "color", ["blue"]
                ),
                lambda client=client: client.bsc_query_sequence(["review"]),
            ):
                with self.assertRaises(HTTPError) as refused:
                    call()
                self.assertEqual(refused.exception.code, status)
                refused.exception.close()

    def test_real_stdio_query_registry_and_identity_selection(self):
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.store.bsc_put_association(
            "sky", "color", "blue", role="primary", dimensions=256
        )
        self.store.bsc_put_sequence(["review"], dimensions=256)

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
                    registry = {
                        tool.name: tool for tool in (await session.list_tools()).tools
                    }
                    for name, arguments, expected in (
                        (
                            "memory_bsc_query_association",
                            {
                                "subject": "sky",
                                "relation": "color",
                                "candidates": ["blue"],
                                "role": "secondary",
                                "dimensions": 256,
                            },
                            [],
                        ),
                        (
                            "memory_bsc_query_association",
                            {
                                "subject": "sky",
                                "relation": "color",
                                "candidates": ["blue"],
                                "role": "primary",
                                "dimensions": 8192,
                            },
                            [],
                        ),
                        (
                            "memory_bsc_query_association",
                            {
                                "subject": "sky",
                                "relation": "color",
                                "candidates": ["blue"],
                                "role": "primary",
                                "dimensions": 256,
                            },
                            [["blue", 1.0]],
                        ),
                        (
                            "memory_bsc_query_sequence",
                            {"sequence": ["review"], "dimensions": 8192},
                            [],
                        ),
                    ):
                        self.assertTrue(registry[name].annotations.readOnlyHint)
                        result = await session.call_tool(name, arguments)
                        self.assertFalse(result.isError, result)
                        self.assertEqual(json.loads(result.content[0].text), {"results": expected})
                        self.assertEqual(result.structuredContent, {"results": expected})
                    result = await session.call_tool(
                        "memory_bsc_query_sequence",
                        {"sequence": ["review"], "dimensions": 256},
                    )
                    self.assertFalse(result.isError, result)
                    sequence = json.loads(result.content[0].text)["results"][0]
                    self.assertEqual(len(result.content), 1)
                    self.assertEqual(sequence["score"], 1.0)
                    self.assertEqual(sequence["items"], ["review"])

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
