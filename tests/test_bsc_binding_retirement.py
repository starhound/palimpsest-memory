"""Explicit experimental purge retires only owned derived source snapshots."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscBindingRetirementTests(unittest.TestCase):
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

    def retiring_pair(self):
        source = remember_verified(
            self.store, "Cedar owner Mira review approve", "fixture"
        )
        expired = self.store.bsc_put_association(
            "Cedar",
            "owner",
            "Mira",
            memory_id=source["id"],
            dimensions=256,
            expires_at="2000-01-01T00:00:00Z",
        )
        invalidated = self.store.bsc_put_sequence(
            ["review", "approve"],
            memory_id=source["id"],
            dimensions=256,
        )
        self.store.bsc_invalidate_projection(projection_id=invalidated["id"])
        return {expired["id"], invalidated["id"]}

    def test_mismatched_binding_identity_refuses_without_mutation(self):
        for column in ("memory_id", "database_id", "namespace", "workspace"):
            with self.subTest(column=column):
                retired = self.retiring_pair()
                with self.store._connection(write=True) as db:
                    db.execute(
                        f"UPDATE bsc_source_bindings_v1 SET {column}='foreign' WHERE projection_id=?",
                        (sorted(retired)[0],),
                    )
                before = self.snapshot()
                for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
                    with self.assertRaises(ValueError):
                        getattr(self.local, operation)()
                    self.assertEqual(self.snapshot(), before)
                with self.store._connection(write=True) as db:
                    db.execute("DELETE FROM bsc_source_bindings_v1")
                    db.execute("DELETE FROM bsc_projections")

    def test_discarded_binding_cleanup_is_not_acknowledged(self):
        from urllib.error import HTTPError

        for client in (self.store, self.local, self.remote()):
            for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
                with self.subTest(client=type(client).__name__, operation=operation):
                    self.retiring_pair()
                    with self.store._connection(write=True) as db:
                        db.execute(
                            "CREATE TRIGGER IF NOT EXISTS discard_retirement BEFORE DELETE ON bsc_source_bindings_v1 BEGIN SELECT RAISE(IGNORE); END"
                        )
                    before = self.snapshot()
                    try:
                        getattr(client, operation)()
                    except HTTPError as exc:
                        self.assertEqual(exc.code, 400)
                        exc.close()
                    except ValueError as exc:
                        self.assertIn(
                            "BSC projection retirement not retained", str(exc)
                        )
                    else:
                        self.fail("discarded binding cleanup was acknowledged")
                    self.assertEqual(self.snapshot(), before)

    def test_public_maintenance_retires_bindings_of_purged_projections(self):
        for client in (self.store, self.local, self.remote()):
            for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
                with self.subTest(client=type(client).__name__, operation=operation):
                    retired = self.retiring_pair()
                    before = self.snapshot()
                    self.assertTrue(
                        retired
                        <= {
                            r["projection_id"] for r in before["bsc_source_bindings_v1"]
                        }
                    )
                    result = getattr(client, operation)()
                    after = self.snapshot()
                    self.assertFalse(
                        retired & {r["id"] for r in after["bsc_projections"]}
                    )
                    self.assertFalse(
                        retired
                        & {r["projection_id"] for r in after["bsc_source_bindings_v1"]}
                    )
                    if operation == "bsc_purge_expired":
                        self.assertEqual(result, {"purged_count": 2})

    def test_active_and_foreign_bindings_and_positive_reads_are_preserved(self):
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
        before = self.snapshot()
        query_before = self.queries(self.local)
        self.assertTrue(query_before[0])
        for client in (self.store, self.local, self.remote()):
            for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
                retired = self.retiring_pair()
                getattr(client, operation)()
                after = self.snapshot()
                self.assertEqual(
                    after["bsc_source_bindings_v1"], before["bsc_source_bindings_v1"]
                )
                self.assertEqual(
                    [r for r in after["bsc_projections"] if r["kind"] != "document"],
                    before["bsc_projections"],
                )
                self.assertEqual(self.queries(self.local), query_before)
                self.assertFalse(retired & {r["id"] for r in after["bsc_projections"]})
        self.assertEqual(self.local.bsc_purge_expired(), {"purged_count": 0})

    def test_absent_table_stays_absent_and_legacy_rows_can_be_purged(self):
        self.retiring_pair()
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_source_bindings_v1")
        self.assertEqual(self.local.bsc_purge_expired(), {"purged_count": 2})
        self.local.bsc_rebuild_projections()
        with self.store._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
                ).fetchone()
            )

    def test_incompatible_table_refuses_before_projection_or_document_mutation(self):
        self.retiring_pair()
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_source_bindings_v1")
            db.execute("CREATE TABLE bsc_source_bindings_v1 (projection_id TEXT)")
        before = self.snapshot()
        for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
            with self.assertRaisesRegex(
                ValueError, "incompatible experimental BSC source binding schema"
            ):
                getattr(self.local, operation)()
            self.assertEqual(self.snapshot(), before)

    def test_later_rebuild_failure_restores_retired_bindings_and_projections(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        from palimpsest import holographic

        self.retiring_pair()
        remember_verified(self.store, "Second source", "fixture")
        before = self.snapshot()
        encode = holographic.encode_text
        for client in (self.store, self.local, self.remote()):
            calls = 0

            def fail_second(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise ValueError("synthetic rebuild failure after retirement")
                return encode(*args, **kwargs)

            with patch("palimpsest.holographic.encode_text", fail_second):
                try:
                    client.bsc_rebuild_projections()
                except HTTPError as exc:
                    self.assertEqual(exc.code, 400)
                    exc.close()
                except ValueError as exc:
                    self.assertIn(
                        "synthetic rebuild failure after retirement", str(exc)
                    )
                else:
                    self.fail("failed rebuild acknowledged")
            self.assertEqual(calls, 2)
            self.assertEqual(self.snapshot(), before)

    def test_discarded_projection_cleanup_rolls_back_binding_retirement(self):
        self.retiring_pair()
        with self.store._connection(write=True) as db:
            db.execute(
                "CREATE TRIGGER discard_projection BEFORE DELETE ON bsc_projections BEGIN SELECT RAISE(IGNORE); END"
            )
        before = self.snapshot()
        for operation in ("bsc_purge_expired", "bsc_rebuild_projections"):
            with self.assertRaisesRegex(
                ValueError, "BSC projection retirement not retained"
            ):
                getattr(self.local, operation)()
            self.assertEqual(self.snapshot(), before)

    def test_real_mcp_explicit_purge_and_rebuild_retire_bindings(self):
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
        self.project(source["id"])
        before = self.queries(self.local)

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
                    for operation in (
                        "memory_bsc_purge_expired",
                        "memory_bsc_rebuild_projections",
                    ):
                        self.assertIn(operation, names)
                        retired = self.retiring_pair()
                        result = await session.call_tool(operation, {})
                        observations.append(
                            (operation, result, retired, self.snapshot())
                        )
            return observations

        observations = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        for operation, result, retired, snapshot in observations:
            self.assertFalse(result.isError, result)
            value = json.loads(result.content[0].text)
            if operation.endswith("purge_expired"):
                self.assertEqual(value, {"purged_count": 2})
            else:
                self.assertEqual(value, {"rebuilt_count": 3, "active_count": 3})
            self.assertFalse(retired & {r["id"] for r in snapshot["bsc_projections"]})
            self.assertFalse(
                retired
                & {r["projection_id"] for r in snapshot["bsc_source_bindings_v1"]}
            )
        self.assertEqual(self.queries(self.local), before)
