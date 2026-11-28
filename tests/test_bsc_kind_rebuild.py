"""Kind-safe explicit document rebuild; disposable synthetic sources only."""

import json
import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscKindRebuildTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote
    project = fixtures.BscSourceAdmissionTests.project
    queries = fixtures.BscSourceAdmissionTests.queries

    def snapshot(self):
        with self.store._connection() as db:
            return {
                table: [
                    dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in ("bsc_projections", "bsc_source_bindings_v1")
            }

    def check_preservation(self, client):
        for dimensions in (256, 8192):
            for first in ("association", "sequence"):
                source = remember_verified(
                    self.store, "Cedar owner Mira review approve", "fixture"
                )
                calls = {
                    "association": lambda source=source,
                    dimensions=dimensions: self.store.bsc_put_association(
                        "Cedar",
                        "owner",
                        "Mira",
                        memory_id=source["id"],
                        dimensions=dimensions,
                    ),
                    "sequence": lambda source=source,
                    dimensions=dimensions: self.store.bsc_put_sequence(
                        ["review", "approve"],
                        memory_id=source["id"],
                        dimensions=dimensions,
                    ),
                }
                calls[first]()
                calls["sequence" if first == "association" else "association"]()
        before = self.snapshot()
        query_before = json.dumps(self.queries(client), sort_keys=True)
        self.assertIn("Mira", query_before)
        result = client.bsc_rebuild_projections()
        after = self.snapshot()
        preserved = [r for r in after["bsc_projections"] if r["kind"] != "document"]
        self.assertEqual(preserved, before["bsc_projections"])
        self.assertEqual(
            after["bsc_source_bindings_v1"], before["bsc_source_bindings_v1"]
        )
        self.assertEqual(json.dumps(self.queries(client), sort_keys=True), query_before)
        documents = [r for r in after["bsc_projections"] if r["kind"] == "document"]
        self.assertEqual(len(documents), 4)
        self.assertEqual(result, {"rebuilt_count": 4, "active_count": 4})

    def test_store_rebuild_preserves_association_and_sequence(self):
        self.check_preservation(self.store)

    def test_local_rebuild_preserves_association_and_sequence(self):
        self.check_preservation(self.local)

    def test_authenticated_http_rebuild_preserves_association_and_sequence(self):
        self.check_preservation(self.remote())

    def test_failed_rebuild_rolls_back_its_purge_and_partial_documents(self):
        from unittest.mock import patch

        from palimpsest import holographic

        for client in (self.store, self.local, self.remote()):
            with self.subTest(client=type(client).__name__):
                if not hasattr(self, "source"):
                    self.source = remember_verified(
                        self.store, "Cedar owner Mira review approve", "fixture"
                    )
                    self.project(self.source["id"])
                    remember_verified(self.store, "Second source document", "fixture")
                    self.store.bsc_put_sequence(
                        ["expired"], expires_at="2000-01-01T00:00:00Z"
                    )
                    invalidated = self.store.bsc_put_association(
                        "Old", "owner", "Before"
                    )
                    self.store.bsc_invalidate_projection(
                        projection_id=invalidated["id"]
                    )
                before = self.snapshot()
                calls = 0
                encode = holographic.encode_text

                def fail_second(*args, encode=encode, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise ValueError("synthetic rebuild encoding failure")
                    return encode(*args, **kwargs)

                from urllib.error import HTTPError

                with patch("palimpsest.holographic.encode_text", fail_second):
                    try:
                        client.bsc_rebuild_projections()
                    except HTTPError as exc:
                        self.assertEqual(exc.code, 400)
                        exc.close()
                    except ValueError as exc:
                        self.assertIn("synthetic rebuild encoding failure", str(exc))
                    else:
                        self.fail("failed rebuild was acknowledged")
                self.assertEqual(calls, 2)
                self.assertEqual(self.snapshot(), before)

    def test_discarded_document_write_refuses_and_rolls_back_purge(self):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        invalidated = self.store.bsc_put_sequence(["retained on failure"])
        self.store.bsc_invalidate_projection(projection_id=invalidated["id"])
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TRIGGER test_discard_document AFTER INSERT ON bsc_projections WHEN NEW.kind='document' BEGIN DELETE FROM bsc_projections WHERE id=NEW.id; END"
            )
        before = self.snapshot()
        for client in (self.store, self.local):
            with self.subTest(client=type(client).__name__):
                with self.assertRaisesRegex(
                    ValueError, "BSC document rebuild not retained"
                ):
                    client.bsc_rebuild_projections()
                self.assertEqual(self.snapshot(), before)

    def test_document_identity_repeat_scope_and_no_source_rebinding(self):
        from palimpsest.holographic import encode_text
        from palimpsest.store import Store

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        for options in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            foreign = Store(self.path, **options)
            other = remember_verified(foreign, "Foreign source", "fixture")
            foreign.bsc_put_sequence(
                ["foreign"], memory_id=other["id"], expires_at="2000-01-01T00:00:00Z"
            )
        with self.store._connection(write=True) as db:
            for name, version, dimensions in (("narrow", 1, 256), ("future", 2, 8192)):
                db.execute(
                    "INSERT INTO bsc_projections(id,namespace,workspace,version,kind,dimensions,vector_hex,memory_id,status) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        name,
                        self.store.namespace,
                        self.store.workspace,
                        version,
                        "document",
                        dimensions,
                        "a" * (dimensions // 4),
                        source["id"],
                        "active",
                    ),
                )
        before = self.snapshot()
        result = self.local.bsc_rebuild_projections()
        self.assertEqual(result, {"rebuilt_count": 1, "active_count": 1})
        after = self.snapshot()
        previous = {r["id"]: r for r in before["bsc_projections"]}
        self.assertEqual(
            {r["id"]: r for r in after["bsc_projections"] if r["id"] in previous},
            previous,
        )
        documents = [r for r in after["bsc_projections"] if r["id"] not in previous]
        self.assertEqual(len(documents), 1)
        document = documents[0]
        self.assertEqual(
            (document["kind"], document["dimensions"], document["version"]),
            ("document", 8192, 1),
        )
        self.assertEqual(
            document["vector_hex"], f"{encode_text(source['content']):02048x}"
        )
        self.assertEqual(self.store.bsc_rebuild_projections(), result)
        self.assertEqual(
            [r["id"] for r in self.snapshot()["bsc_projections"]],
            [r["id"] for r in after["bsc_projections"]],
        )
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Changed eligible source", source["id"]),
            )
        self.local.bsc_rebuild_projections()
        final = self.snapshot()
        self.assertEqual(
            final["bsc_source_bindings_v1"], before["bsc_source_bindings_v1"]
        )
        self.assertEqual(self.queries(self.local), ([], []))
        current = next(r for r in final["bsc_projections"] if r["id"] == document["id"])
        self.assertEqual(
            current["vector_hex"], f"{encode_text('Changed eligible source'):02048x}"
        )

    def test_empty_and_successful_purge_counts(self):
        self.assertEqual(
            self.local.bsc_rebuild_projections(),
            {"rebuilt_count": 0, "active_count": 0},
        )
        self.store.bsc_put_sequence(["expired"], expires_at="2000-01-01T00:00:00Z")
        projection = self.store.bsc_put_association("Old", "owner", "Mira")
        self.store.bsc_invalidate_projection(projection_id=projection["id"])
        self.assertEqual(
            self.local.bsc_rebuild_projections(),
            {"rebuilt_count": 0, "active_count": 0},
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM bsc_projections").fetchone()[0], 0
            )

    def test_discarded_update_refuses_without_changing_previous_batch(self):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        self.store.bsc_rebuild_projections()
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TRIGGER test_discard_document_update AFTER UPDATE ON bsc_projections WHEN NEW.kind='document' BEGIN UPDATE bsc_projections SET vector_hex='00' WHERE id=NEW.id; END"
            )
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "BSC document rebuild not retained"):
            self.local.bsc_rebuild_projections()
        self.assertEqual(self.snapshot(), before)

    def test_real_mcp_rebuild_preserves_positive_queries(self):
        import asyncio
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        self.project(source["id"])
        before = self.snapshot()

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
                    self.assertIn("memory_bsc_rebuild_projections", names)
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
                            observations.append(
                                (stage, name, await session.call_tool(name, args))
                            )
                        if stage == "before":
                            observations.append(
                                (
                                    "rebuild",
                                    "memory_bsc_rebuild_projections",
                                    await session.call_tool(
                                        "memory_bsc_rebuild_projections", {}
                                    ),
                                )
                            )
            return observations

        observations = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        results = {}
        for stage, name, result in observations:
            self.assertFalse(result.isError, result)
            value = json.loads(result.content[0].text)
            if stage == "rebuild":
                self.assertEqual(value, {"rebuilt_count": 1, "active_count": 1})
            else:
                self.assertEqual(result.structuredContent, value)
                results[(stage, name)] = value
        for name in ("memory_bsc_query_association", "memory_bsc_query_sequence"):
            self.assertEqual(results[("before", name)], results[("after", name)])
            self.assertTrue(results[("before", name)]["results"])
        after = self.snapshot()
        self.assertEqual(
            [r for r in after["bsc_projections"] if r["kind"] != "document"],
            before["bsc_projections"],
        )
        self.assertEqual(
            after["bsc_source_bindings_v1"], before["bsc_source_bindings_v1"]
        )
