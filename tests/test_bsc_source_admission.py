"""Source-linked experimental projections cannot bypass source read admission."""

import tempfile
import threading
import unittest
from pathlib import Path

from palimpsest.client import LocalClient, RemoteClient
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class BscSourceAdmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.identity = Identity("reader", "fixture", "global")
        self.local = LocalClient(Service(self.store), self.identity)

    def remote(self):
        from adapters.global_http import serve

        server = serve(self.path, "127.0.0.1", 0, "synthetic-source-token")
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
        self.remote_store = server.RequestHandlerClass.service.store
        return RemoteClient(
            f"http://127.0.0.1:{server.server_port}", credential["token"], self.identity
        )

    def project(self, memory_id):
        association = self.store.bsc_put_association(
            "Cedar", "owner", "Mira", memory_id=memory_id, dimensions=256
        )
        sequence = self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=memory_id, dimensions=256
        )
        return association, sequence

    def queries(self, client):
        return (
            client.bsc_query_association("Cedar", "owner", ["Mira"], dimensions=256),
            client.bsc_query_sequence(["review", "approve"], dimensions=256),
        )

    def test_source_forgotten_during_scoring_is_not_returned(self):
        from unittest.mock import patch

        from palimpsest import holographic

        original = holographic.similarity
        for client in (self.store, self.local, self.remote()):
            for kind in ("association", "sequence"):
                with self.subTest(client=type(client).__name__, kind=kind):
                    source = remember_verified(
                        self.store, "Cedar owner Mira review approve", "fixture"
                    )
                    self.project(source["id"])
                    fired = False

                    def forget_while_scoring(*args, client=client, source=source, **kwargs):
                        nonlocal fired
                        if not fired:
                            fired = True
                            active_store = self.remote_store if isinstance(client, RemoteClient) else self.store
                            active_store.forget(source["id"])
                        return original(*args, **kwargs)

                    with patch("palimpsest.holographic.similarity", forget_while_scoring):
                        if kind == "association":
                            result = client.bsc_query_association(
                                "Cedar", "owner", ["Mira"], dimensions=256
                            )
                        else:
                            result = client.bsc_query_sequence(
                                ["review", "approve"], dimensions=256
                            )
                    self.assertTrue(fired)
                    self.assertEqual(result, [])

    def test_forgotten_link_is_suppressed_after_eligible_public_read(self):
        source = remember_verified(self.store, "Cedar owner Mira review approve", "fixture")
        self.project(source["id"])
        clients = (self.store, self.local, self.remote())
        for client in clients:
            association, sequence = self.queries(client)
            self.assertEqual([list(row) for row in association], [["Mira", 1.0]])
            self.assertEqual(sequence[0]["memory_id"], source["id"])
            self.assertEqual(sequence[0]["score"], 1.0)
        self.store.forget(source["id"])
        for client in clients:
            with self.subTest(client=type(client).__name__):
                self.assertEqual(self.queries(client), ([], []))

    def test_linked_source_scope_and_policy_controls(self):
        clients = (self.store, self.local, self.remote())
        cases = [
            ("private-other", {"visibility": "private", "owner_agent": "other", "owner_deployment": "fixture"}, None),
            ("agent-other", {"visibility": "agent", "owner_agent": "other", "owner_deployment": "fixture"}, None),
            ("future", {"t_valid": "2999-01-01T00:00:00Z"}, None),
            ("stale", {}, ("stale_status", "stale")),
            ("conflict", {}, ("conflict_status", "unresolved")),
            ("low-support", {}, ("support_score", 0.0)),
        ]
        cases += [(category, {"category": category}, None) for category in
                  ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative")]
        for name, options, mutation in cases:
            with self.subTest(case=name):
                # Explicit repair is setup only; excluded categories remain raw.
                if options.get("category"):
                    source = self.store.remember("Cedar owner Mira review approve", "fixture", **options)
                else:
                    source = remember_verified(self.store, "Cedar owner Mira review approve", "fixture", **options)
                if mutation:
                    column, value = mutation
                    with self.store._connection(write=True) as db:
                        db.execute(f"UPDATE memories SET {column}=? WHERE id=?", (value, source["id"]))
                projections = self.project(source["id"])
                for client in clients:
                    with self.subTest(client=type(client).__name__):
                        self.assertEqual(self.queries(client), ([], []))
                for projection in projections:
                    self.store.bsc_invalidate_projection(projection_id=projection["id"])

    def test_dangling_foreign_unverified_and_expired_links_are_excluded(self):
        sources = ["missing-source"]
        sources.append(self.store.remember("Cedar owner Mira review approve", "fixture")["id"])
        for scope in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            foreign = Store(self.path, **scope)
            sources.append(remember_verified(foreign, "Cedar owner Mira review approve", "fixture")["id"])
        expired = remember_verified(self.store, "Cedar owner Mira review approve", "fixture")
        with self.store._connection(write=True) as db:
            db.execute("INSERT OR REPLACE INTO retention(fact_id,expires_at) VALUES(?,?)",
                       (expired["id"], "2000-01-01T00:00:00Z"))
        sources.append(expired["id"])
        clients = (self.store, self.local, self.remote())
        for memory_id in sources:
            with self.subTest(memory_id=memory_id):
                self.project(memory_id)
                for client in clients:
                    self.assertEqual(self.queries(client), ([], []))

    def test_owned_private_source_requires_matching_principal(self):
        source = remember_verified(self.store, "Cedar owner Mira review approve", "fixture",
                                   visibility="private", owner_agent="reader", owner_deployment="fixture")
        self.project(source["id"])
        self.assertEqual(self.queries(self.store), ([], []))
        for client in (self.local, self.remote()):
            association, sequence = self.queries(client)
            self.assertEqual([list(row) for row in association], [["Mira", 1.0]])
            self.assertEqual(sequence[0]["memory_id"], source["id"])

    def test_standalone_projections_remain_synthetic_and_read_only(self):
        self.project(None)
        readonly = Store(self.path, read_only=True)
        before = self.path.read_bytes()
        association, sequence = self.queries(readonly)
        self.assertEqual([list(row) for row in association], [["Mira", 1.0]])
        self.assertIsNone(sequence[0]["memory_id"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_real_mcp_linked_source_positive_then_forget(self):
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        source = remember_verified(self.store, "Cedar owner Mira review approve", "fixture")
        self.project(source["id"])

        async def exercise():
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                      "--db", str(self.path)],
                env={k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ},
            )
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    calls = (
                        ("memory_bsc_query_association", {"subject": "Cedar", "relation": "owner",
                         "candidates": ["Mira"], "dimensions": 256}),
                        ("memory_bsc_query_sequence", {"sequence": ["review", "approve"], "dimensions": 256}),
                    )
                    for name, args in calls:
                        self.assertIn(name, names)
                        result = await session.call_tool(name, args)
                        self.assertFalse(result.isError, result)
                        envelope = json.loads(result.content[0].text)
                        self.assertEqual(result.structuredContent, envelope)
                        if name.endswith("association"):
                            self.assertEqual(envelope, {"results": [["Mira", 1.0]]})
                        else:
                            row = envelope["results"][0]
                            self.assertEqual(row["memory_id"], source["id"])
                            self.assertEqual(row["score"], 1.0)
                    self.store.forget(source["id"])
                    for name, args in calls:
                        result = await session.call_tool(name, args)
                        self.assertFalse(result.isError, result)
                        self.assertEqual(json.loads(result.content[0].text), {"results": []})
                        self.assertEqual(result.structuredContent, {"results": []})

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
