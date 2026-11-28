"""Replay contracts for explicit experimental projection invalidation."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscInvalidationReplayTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote

    def project(self, memory_id=None):
        return self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=memory_id, dimensions=256
        )

    def test_direct_repeat_returns_original_without_invalidating_later_rows(self):
        source = remember_verified(self.store, "Cedar review approve", "fixture")
        self.project(source["id"])
        args = dict(memory_id=source["id"], request_id="invalidate-key")
        first = self.store.bsc_invalidate_projection(**args, principal=self.identity)
        self.assertEqual(first, {"invalidated_count": 1})
        self.assertEqual(
            self.store.bsc_invalidate_projection(**args, principal=self.identity), first
        )
        later = self.project(source["id"])
        self.assertEqual(
            self.store.bsc_invalidate_projection(**args, principal=self.identity), first
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT status FROM bsc_projections WHERE id=?", (later["id"],)
                ).fetchone()[0],
                "active",
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                1,
            )

    def test_public_and_direct_share_receipt_with_exactly_one_success_audit(self):
        projection = self.project()
        args = dict(projection_id=projection["id"], request_id="public-invalidate")
        first = self.local.bsc_invalidate_projection(**args)
        self.assertEqual(first, {"invalidated_count": 1})
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_invalidate_projection(**args), first)
        self.assertEqual(
            self.store.bsc_invalidate_projection(**args, principal=self.identity), first
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_invalidate_projection' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )

    def snapshot(self):
        with self.store._connection() as db:
            return [
                tuple(row)
                for row in db.execute(
                    "SELECT id,status,updated_at FROM bsc_projections ORDER BY id"
                )
            ]

    def test_changed_selector_actor_scope_and_operation_conflict(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.identity import Identity
        from palimpsest.store import Store

        projection = self.project()
        args = dict(projection_id=projection["id"], request_id="bound-invalidate")
        self.store.bsc_invalidate_projection(**args, principal=self.identity)
        before = self.snapshot()
        for changes in (
            {"projection_id": "missing"},
            {"memory_id": "missing"},
            {"document_name": "notes"},
            {"projection_id": None},
        ):
            with self.subTest(changes=changes), self.assertRaises(IdempotencyConflict):
                self.store.bsc_invalidate_projection(
                    **dict(args, **changes), principal=self.identity
                )
        for principal in (
            None,
            Identity("other", "fixture", "global"),
            Identity("reader", "other", "global"),
            Identity("reader", "fixture", "other"),
        ):
            with (
                self.subTest(principal=principal),
                self.assertRaises(IdempotencyConflict),
            ):
                self.store.bsc_invalidate_projection(**args, principal=principal)
        for scope in ({"namespace": "other"}, {"workspace": "other"}):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                Store(self.path, **scope).bsc_invalidate_projection(
                    **args, principal=self.identity
                )
        with self.assertRaises(IdempotencyConflict):
            self.store.bsc_put_sequence(
                ["review"], request_id=args["request_id"], principal=self.identity
            )
        self.assertEqual(self.snapshot(), before)

    def test_restart_and_public_replay_preserve_later_matching_rows(self):
        from palimpsest.store import Store

        source = remember_verified(self.store, "Cedar review approve", "fixture")
        self.project(source["id"])
        args = dict(memory_id=source["id"], request_id="restart-invalidate")
        first = self.local.bsc_invalidate_projection(**args)
        later = self.project(source["id"])
        self.assertEqual(
            Store(self.path).bsc_invalidate_projection(**args, principal=self.identity),
            first,
        )
        self.assertEqual(self.remote().bsc_invalidate_projection(**args), first)
        recalled = self.local.bsc_query_sequence(["review", "approve"], dimensions=256)
        self.assertEqual([row["id"] for row in recalled], [later["id"]])
        self.store.bsc_purge_expired()
        self.assertEqual(self.local.bsc_invalidate_projection(**args), first)
        self.assertEqual(
            [
                row["id"]
                for row in self.local.bsc_query_sequence(
                    ["review", "approve"], dimensions=256
                )
            ],
            [later["id"]],
        )

    def test_selector_union_counts_once_and_scope_remains_local(self):
        from palimpsest.store import Store

        source = remember_verified(self.store, "Cedar review approve", "fixture")
        one, two, three, untouched = (
            self.project(source["id"]),
            self.project(source["id"]),
            self.project(),
            self.project(),
        )
        with self.store._connection(write=True) as db:
            for row in (one, three):
                db.execute(
                    "UPDATE bsc_projections SET document_name='notes' WHERE id=?",
                    (row["id"],),
                )
        foreign_ids = []
        for scope in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            foreign = Store(self.path, **scope)
            row = foreign.bsc_put_sequence(
                ["review"], memory_id=source["id"], dimensions=256
            )
            foreign_ids.append(row["id"])
            with foreign._connection(write=True) as db:
                db.execute(
                    "UPDATE bsc_projections SET document_name='notes' WHERE id=?",
                    (row["id"],),
                )
        args = dict(
            projection_id=one["id"],
            memory_id=source["id"],
            document_name="notes",
            request_id="union",
        )
        first = self.local.bsc_invalidate_projection(**args)
        self.assertEqual(first, {"invalidated_count": 3})
        self.assertEqual(self.remote().bsc_invalidate_projection(**args), first)
        with self.store._connection() as db:
            statuses = dict(db.execute("SELECT id,status FROM bsc_projections"))
        for row in (one, two, three):
            self.assertEqual(statuses[row["id"]], "invalidated")
        for ident in (untouched["id"], *foreign_ids):
            self.assertEqual(statuses[ident], "active")

    def test_omitted_null_and_no_selector_preserve_existing_success(self):
        for index, client in enumerate((self.store, self.local, self.remote())):
            for keyed_null in (False, True):
                row = self.project()
                args = {"projection_id": row["id"]}
                if keyed_null:
                    args["request_id"] = None
                self.assertEqual(
                    client.bsc_invalidate_projection(**args), {"invalidated_count": 1}
                )
                self.assertEqual(
                    client.bsc_invalidate_projection(**args), {"invalidated_count": 0}
                )
            row = self.project()
            args = {"request_id": f"no-selector-{index}"}
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 0}
            )
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 0}
            )
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute(
                        "SELECT status FROM bsc_projections WHERE id=?", (row["id"],)
                    ).fetchone()[0],
                    "active",
                )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE operation='bsc_invalidate_projection'"
                ).fetchone()[0],
                3,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_invalidate_projection' AND outcome='ok'"
                ).fetchone()[0],
                10,
            )

    def test_request_append_failure_rolls_back_status_and_key(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        remote = self.remote()
        for index, (client, active) in enumerate(
            (
                (self.store, self.store),
                (self.local, self.store),
                (remote, self.remote_store),
            )
        ):
            row = self.project()
            args = dict(projection_id=row["id"], request_id=f"request-fault-{index}")
            before = self.snapshot()
            original = active._save_idempotent_result

            def fail(*a, original=original, **kw):
                original(*a, **kw)
                raise ValueError("synthetic invalidation receipt fault")

            with patch.object(active, "_save_idempotent_result", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_invalidate_projection(**args)
                if isinstance(caught.exception, HTTPError):
                    self.assertEqual(caught.exception.code, 400)
                    caught.exception.close()
            self.assertEqual(self.snapshot(), before)
            with self.store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM requests WHERE request_id=?",
                        (args["request_id"],),
                    ).fetchone()
                )
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 1}
            )
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 1}
            )

    def test_success_audit_append_failure_rolls_back_status_request_and_audit(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        remote = self.remote()
        for index, (client, active) in enumerate(
            ((self.local, self.store), (remote, self.remote_store))
        ):
            row = self.project()
            args = dict(projection_id=row["id"], request_id=f"audit-fault-{index}")
            before = self.snapshot()
            original = active.audit_event

            def fail(*a, original=original, **kw):
                result = original(*a, **kw)
                if a[4] == "ok":
                    raise ValueError("synthetic invalidation audit fault")
                return result

            with patch.object(active, "audit_event", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_invalidate_projection(**args)
                if isinstance(caught.exception, HTTPError):
                    self.assertEqual(caught.exception.code, 400)
                    caught.exception.close()
            self.assertEqual(self.snapshot(), before)
            with self.store._connection() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT 1 FROM requests WHERE request_id=?",
                        (args["request_id"],),
                    ).fetchone()
                )
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM audit_events WHERE operation='bsc_invalidate_projection' AND outcome='ok'"
                    ).fetchone()[0],
                    index,
                )
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 1}
            )
            self.assertEqual(
                client.bsc_invalidate_projection(**args), {"invalidated_count": 1}
            )

    def test_outer_transaction_rollback_does_not_acknowledge_invalidation(self):
        row = self.project()
        args = dict(projection_id=row["id"], request_id="outer-rollback")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with self.store.transaction():
                self.local.bsc_invalidate_projection(**args)
                raise ValueError("outer rollback")
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM requests WHERE request_id=?", (args["request_id"],)
                ).fetchone()
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_invalidate_projection' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.local.bsc_invalidate_projection(**args), {"invalidated_count": 1}
        )

    def test_concurrent_direct_and_service_repeat_commit_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from palimpsest.client import LocalClient
        from palimpsest.service import Service
        from palimpsest.store import Store

        row = self.project()
        args = dict(projection_id=row["id"], request_id="concurrent-invalidate")
        barrier = Barrier(4)

        def write(index):
            store = Store(self.path)
            client = LocalClient(Service(store), self.identity) if index % 2 else store
            barrier.wait(timeout=10)
            return (
                client.bsc_invalidate_projection(**args)
                if index % 2
                else store.bsc_invalidate_projection(**args, principal=self.identity)
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write, range(4)))
        self.assertEqual(results, [{"invalidated_count": 1}] * 4)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                1,
            )

    def test_invalid_request_ids_refuse_before_status_change(self):
        row = self.project()
        before = self.snapshot()
        for value in ("", 7, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.bsc_invalidate_projection(
                    projection_id=row["id"], request_id=value
                )
        self.assertEqual(self.snapshot(), before)

    def test_direct_receipt_public_replay_does_not_add_audit_and_defaults_match(self):
        from contracts.operations import REGISTRY

        self.assertTrue(REGISTRY["bsc_invalidate_projection"].idempotent)
        row = self.project()
        args = dict(projection_id=row["id"], request_id="direct-receipt")
        first = self.store.bsc_invalidate_projection(**args, principal=self.identity)
        self.assertEqual(
            self.local.bsc_invalidate_projection(
                **dict(args, memory_id=None, document_name=None)
            ),
            first,
        )
        self.assertEqual(self.remote().bsc_invalidate_projection(**args), first)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_invalidate_projection' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )

    def test_authenticated_http_changed_selector_and_actor_return_conflict(self):
        from urllib.error import HTTPError

        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity
        from palimpsest.security import CredentialRegistry

        row = self.project()
        args = dict(projection_id=row["id"], request_id="http-invalidate")
        client = self.remote()
        client.bsc_invalidate_projection(**args)
        security = CredentialRegistry(self.remote_store)
        credential = security.provision("other", "fixture", "global", "read-write")
        other = RemoteClient(
            client.endpoint, credential["token"], Identity("other", "fixture", "global")
        )
        before = self.snapshot()
        for target, payload in (
            (client, dict(args, document_name="notes")),
            (other, args),
        ):
            with self.assertRaises(HTTPError) as caught:
                target.bsc_invalidate_projection(**payload)
            self.assertEqual(caught.exception.code, 409)
            caught.exception.close()
        self.assertEqual(self.snapshot(), before)

    def test_real_mcp_replay_conflict_unkeyed_success_and_query_suppression(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        row = self.project()
        args = dict(projection_id=row["id"], request_id="mcp-invalidate")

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
                    tools = {
                        tool.name: tool for tool in (await session.list_tools()).tools
                    }
                    self.assertIn(
                        "request_id",
                        tools["memory_bsc_invalidate_projection"].inputSchema[
                            "properties"
                        ],
                    )
                    query = {"sequence": ["review", "approve"], "dimensions": 256}
                    observations.append(
                        await session.call_tool("memory_bsc_query_sequence", query)
                    )
                    for payload in (
                        args,
                        args,
                        dict(args, projection_id="missing"),
                        dict(args, request_id=None),
                    ):
                        observations.append(
                            await session.call_tool(
                                "memory_bsc_invalidate_projection", payload
                            )
                        )
                    observations.append(
                        await session.call_tool("memory_bsc_query_sequence", query)
                    )
            return observations

        results = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        for index in (0, 1, 2, 4, 5):
            self.assertFalse(results[index].isError, results[index])
        self.assertEqual(
            [r["id"] for r in json.loads(results[0].content[0].text)["results"]],
            [row["id"]],
        )
        self.assertEqual(
            json.loads(results[1].content[0].text), {"invalidated_count": 1}
        )
        self.assertEqual(
            json.loads(results[2].content[0].text), {"invalidated_count": 1}
        )
        self.assertTrue(results[3].isError)
        self.assertEqual(
            json.loads(results[4].content[0].text), {"invalidated_count": 0}
        )
        self.assertEqual(json.loads(results[5].content[0].text), {"results": []})
