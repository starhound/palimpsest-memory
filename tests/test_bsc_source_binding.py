"""Exact source-snapshot binding for experimental, not source-authorized, BSC."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscSourceBindingTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote
    project = fixtures.BscSourceAdmissionTests.project
    queries = fixtures.BscSourceAdmissionTests.queries

    def test_changed_eligible_source_cannot_publish_old_projection(self):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        clients = (self.store, self.local, self.remote())
        for client in clients:
            association, sequence = self.queries(client)
            self.assertEqual([list(row) for row in association], [["Mira", 1.0]])
            self.assertEqual(sequence[0]["memory_id"], source["id"])
        # Controlled storage fault: source remains independently eligible.
        # Supported correction creates another revision; this does not pretend
        # that arbitrary in-place edits are a public lifecycle API.
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Cedar owner Niko revise defer", source["id"]),
            )
        self.assertTrue(self.store.provenance_inspect(source["id"])["eligible"])
        self.assertEqual(
            self.store.inspect(source["id"])["content"], "Cedar owner Niko revise defer"
        )
        for client in clients:
            with self.subTest(client=type(client).__name__):
                self.assertEqual(self.queries(client), ([], []))

    def test_source_changed_during_scoring_is_suppressed(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.client import RemoteClient

        original = holographic.similarity
        for client in (self.store, self.local, self.remote()):
            for kind in ("association", "sequence"):
                with self.subTest(client=type(client).__name__, kind=kind):
                    source = remember_verified(
                        self.store, "Cedar owner Mira review approve", "fixture"
                    )
                    projections = self.project(source["id"])
                    fired = False

                    def change(*args, client=client, source=source, **kwargs):
                        nonlocal fired
                        if not fired:
                            fired = True
                            active = (
                                self.remote_store
                                if isinstance(client, RemoteClient)
                                else self.store
                            )
                            with active._connection(write=True) as db:
                                db.execute(
                                    "UPDATE memories SET content=? WHERE id=?",
                                    ("Cedar owner Niko revise defer", source["id"]),
                                )
                        return original(*args, **kwargs)

                    with patch("palimpsest.holographic.similarity", change):
                        if kind == "association":
                            result = client.bsc_query_association(
                                "Cedar", "owner", ["Mira"], dimensions=256
                            )
                        else:
                            result = client.bsc_query_sequence(
                                ["review", "approve"], dimensions=256
                            )
                    self.assertTrue(fired)
                    self.assertTrue(
                        self.store.provenance_inspect(source["id"])["eligible"]
                    )
                    self.assertEqual(result, [])
                    for projection in projections:
                        self.store.bsc_invalidate_projection(
                            projection_id=projection["id"]
                        )

    def test_legacy_unbound_links_are_not_adopted_on_read_or_recovery(self):
        from palimpsest.store import Store

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        projections = self.project(source["id"])
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_source_bindings_v1")
        for projection in projections:
            self.store.bsc_invalidate_projection(projection_id=projection["id"])
            self.store.bsc_recover_projections(projection_id=projection["id"])
        readonly = Store(self.path, read_only=True)
        before = self.path.read_bytes()
        self.assertEqual(self.queries(readonly), ([], []))
        self.assertEqual(self.path.read_bytes(), before)
        with readonly._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
                ).fetchone()
            )
        self.project(None)
        self.assertEqual(
            [list(row) for row in self.queries(readonly)[0]], [["Mira", 1.0]]
        )

    def test_exact_snapshot_survives_readonly_restart_and_sqlite_restore(self):
        import sqlite3
        from contextlib import closing

        from palimpsest.store import Store

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        expected = self.queries(self.store)
        restore = self.path.with_name("restored.db")
        with (
            closing(sqlite3.connect(self.path)) as source_db,
            closing(sqlite3.connect(restore)) as restored,
        ):
            source_db.backup(restored)
        for path in (self.path, restore):
            store = Store(path, read_only=True)
            before = path.read_bytes()
            self.assertEqual(self.queries(store), expected)
            self.assertEqual(path.read_bytes(), before)

    def test_binding_failure_rolls_back_both_projection_producers(self):
        from unittest.mock import patch

        from palimpsest import bsc_source_binding

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        capture = bsc_source_binding.capture

        def fail_after_capture(*args):
            capture(*args)
            raise ValueError("synthetic binding persistence failure")

        for call in (
            lambda: self.store.bsc_put_association(
                "Cedar", "owner", "Mira", memory_id=source["id"], dimensions=256
            ),
            lambda: self.local.bsc_put_sequence(
                ["review", "approve"], memory_id=source["id"], dimensions=256
            ),
        ):
            with patch("palimpsest.bsc_source_binding.capture", fail_after_capture):
                with self.assertRaisesRegex(
                    ValueError, "synthetic binding persistence failure"
                ):
                    call()
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM bsc_projections").fetchone()[0], 0
                )
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
                    ).fetchone()
                )

    def test_binding_identity_mismatch_and_schema_drift_are_not_adopted(self):
        from palimpsest.store import Store

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE bsc_source_bindings_v1 SET database_id='foreign'")
        self.assertEqual(self.queries(self.store), ([], []))
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_source_bindings_v1")
            db.execute("CREATE TABLE bsc_source_bindings_v1 (projection_id TEXT)")
        readonly = Store(self.path, read_only=True)
        before = self.path.read_bytes()
        for call in (
            lambda: readonly.bsc_query_association(
                "Cedar", "owner", ["Mira"], dimensions=256
            ),
            lambda: readonly.bsc_query_sequence(["review", "approve"], dimensions=256),
            lambda: self.store.bsc_put_association(
                "Cedar", "owner", "Mira", memory_id=source["id"], dimensions=256
            ),
            lambda: self.store.bsc_put_sequence(
                ["review", "approve"], memory_id=source["id"], dimensions=256
            ),
        ):
            with self.assertRaisesRegex(
                ValueError, "incompatible experimental BSC source binding schema"
            ):
                call()
        self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_new_projection_binds_current_content_without_reviving_old_rows(
        self,
    ):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        old_association, old_sequence = self.project(source["id"])
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Cedar owner Niko revise defer", source["id"]),
            )
        reader = self.remote()
        self.assertEqual(self.queries(reader), ([], []))
        reader.bsc_put_association(
            "Cedar", "owner", "Niko", memory_id=source["id"], dimensions=256
        )
        reader.bsc_put_sequence(
            ["revise", "defer"], memory_id=source["id"], dimensions=256
        )
        self.assertEqual(
            reader.bsc_query_association("Cedar", "owner", ["Niko"], dimensions=256),
            [["Niko", 1.0]],
        )
        rows = reader.bsc_query_sequence(["revise", "defer"], dimensions=256)
        self.assertEqual([row["items"] for row in rows], [["revise", "defer"]])
        self.assertNotIn(old_sequence["id"], [row["id"] for row in rows])
        self.store.bsc_invalidate_projection(projection_id=old_association["id"])
        self.store.bsc_recover_projections(projection_id=old_association["id"])
        self.assertEqual(
            reader.bsc_query_association("Cedar", "owner", ["Niko"], dimensions=256),
            [["Niko", 1.0]],
        )

    def test_real_mcp_positive_then_exact_snapshot_change(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )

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
            observations = []
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = {tool.name for tool in (await session.list_tools()).tools}
                    for name, args in (
                        (
                            "memory_bsc_put_association",
                            {
                                "subject": "Cedar",
                                "relation": "owner",
                                "value": "Mira",
                                "memory_id": source["id"],
                                "dimensions": 256,
                            },
                        ),
                        (
                            "memory_bsc_put_sequence",
                            {
                                "items": ["review", "approve"],
                                "memory_id": source["id"],
                                "dimensions": 256,
                            },
                        ),
                    ):
                        self.assertIn(name, names)
                        created = await session.call_tool(name, args)
                        self.assertFalse(created.isError, created)
                    calls = (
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
                            "memory_bsc_query_sequence",
                            {"sequence": ["review", "approve"], "dimensions": 256},
                        ),
                    )
                    for stage in ("before", "after"):
                        for name, args in calls:
                            self.assertIn(name, names)
                            result = await session.call_tool(name, args)
                            observations.append((stage, name, result))
                        with self.store._connection(write=True) as db:
                            db.execute(
                                "UPDATE memories SET content=? WHERE id=?",
                                ("Cedar owner Niko revise defer", source["id"]),
                            )
            return observations

        observations = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        for stage, name, result in observations:
            self.assertFalse(result.isError, result)
            envelope = json.loads(result.content[0].text)
            self.assertEqual(result.structuredContent, envelope)
            if stage == "after":
                self.assertEqual(envelope, {"results": []})
            elif name.endswith("association"):
                self.assertEqual(envelope, {"results": [["Mira", 1.0]]})
            else:
                self.assertEqual(envelope["results"][0]["items"], ["review", "approve"])

    def test_discarded_binding_is_not_acknowledged_as_an_active_projection(self):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TRIGGER test_discard_binding AFTER INSERT ON bsc_source_bindings_v1 BEGIN DELETE FROM bsc_source_bindings_v1 WHERE projection_id=NEW.projection_id; END"
            )
        for call in (
            lambda: self.store.bsc_put_association(
                "Cedar", "owner", "Mira", memory_id=source["id"], dimensions=256
            ),
            lambda: self.local.bsc_put_sequence(
                ["review", "approve"], memory_id=source["id"], dimensions=256
            ),
        ):
            with self.assertRaisesRegex(
                ValueError, "experimental BSC source binding not retained"
            ):
                call()
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM bsc_projections").fetchone()[0], 2
                )
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM bsc_source_bindings_v1"
                    ).fetchone()[0],
                    2,
                )
