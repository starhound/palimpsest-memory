"""Original-result replay for explicit experimental derived-projection purge."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscPurgeReplayTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote

    def project(self):
        source = remember_verified(self.store, "Cedar review approve", "fixture")
        return self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=source["id"], dimensions=256
        )

    def retire(self):
        row = self.project()
        self.store.bsc_invalidate_projection(projection_id=row["id"])
        return row

    def snapshot(self):
        with self.store._connection() as db:
            return {
                table: [
                    tuple(row)
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in ("bsc_projections", "bsc_source_bindings_v1")
            }

    def test_direct_repeat_returns_original_without_purging_later_rows(self):
        self.retire()
        args = {"request_id": "purge-key", "principal": self.identity}
        first = self.store.bsc_purge_expired(**args)
        self.assertEqual(first, {"purged_count": 1})
        self.assertEqual(self.store.bsc_purge_expired(**args), first)
        self.retire()
        before = self.snapshot()
        self.assertEqual(self.store.bsc_purge_expired(**args), first)
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id='purge-key'"
                ).fetchone()[0],
                1,
            )

    def test_public_and_direct_share_receipt_with_one_success_audit(self):
        self.retire()
        args = {"request_id": "public-purge"}
        first = self.local.bsc_purge_expired(**args)
        self.assertEqual(first, {"purged_count": 1})
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_purge_expired(**args), first)
        self.assertEqual(
            self.store.bsc_purge_expired(**args, principal=self.identity), first
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_purge_expired' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )

    def test_restart_and_public_retry_leave_later_expired_bindings_untouched(self):
        from palimpsest.store import Store

        self.retire()
        args = {"request_id": "restart-purge"}
        first = self.local.bsc_purge_expired(**args)
        later = self.project()
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE bsc_projections SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                (later["id"],),
            )
        before = self.snapshot()
        self.assertEqual(
            Store(self.path).bsc_purge_expired(**args, principal=self.identity), first
        )
        self.assertEqual(self.remote().bsc_purge_expired(**args), first)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(before["bsc_source_bindings_v1"]), 1)
        self.assertEqual(self.local.bsc_purge_expired(), {"purged_count": 1})
        self.assertEqual(
            self.snapshot(), {"bsc_projections": [], "bsc_source_bindings_v1": []}
        )
        self.assertEqual(self.local.bsc_purge_expired(**args), first)

    def test_changed_actor_scope_and_operation_conflict_without_cleanup(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.identity import Identity
        from palimpsest.store import Store

        self.retire()
        args = {"request_id": "bound-purge"}
        self.store.bsc_purge_expired(**args, principal=self.identity)
        self.retire()
        before = self.snapshot()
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
                self.store.bsc_purge_expired(**args, principal=principal)
        for scope in ({"namespace": "other"}, {"workspace": "other"}):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                Store(self.path, **scope).bsc_purge_expired(
                    **args, principal=self.identity
                )
        with self.assertRaises(IdempotencyConflict):
            self.store.bsc_invalidate_projection(**args, principal=self.identity)
        self.assertEqual(self.snapshot(), before)

    def test_omitted_null_and_keyed_empty_results_keep_original_semantics(self):
        for index, client in enumerate((self.store, self.local, self.remote())):
            for payload in ({}, {"request_id": None}):
                self.retire()
                self.assertEqual(
                    client.bsc_purge_expired(**payload), {"purged_count": 1}
                )
                self.assertEqual(
                    client.bsc_purge_expired(**payload), {"purged_count": 0}
                )
            args = {"request_id": f"empty-{index}"}
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 0})
            self.retire()
            before = self.snapshot()
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 0})
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(client.bsc_purge_expired(), {"purged_count": 1})
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE operation='bsc_purge_expired'"
                ).fetchone()[0],
                3,
            )

    def test_request_append_failure_rolls_back_projections_bindings_and_key(self):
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
            self.retire()
            args = {"request_id": f"receipt-fault-{index}"}
            before = self.snapshot()
            original = active._save_idempotent_result

            def fail(*a, original=original, **kw):
                original(*a, **kw)
                raise ValueError("synthetic purge receipt fault")

            with patch.object(active, "_save_idempotent_result", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_purge_expired(**args)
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
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 1})
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 1})

    def test_success_audit_append_failure_rolls_back_all_state(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        remote = self.remote()
        for index, (client, active) in enumerate(
            ((self.local, self.store), (remote, self.remote_store))
        ):
            self.retire()
            args = {"request_id": f"audit-fault-{index}"}
            before = self.snapshot()
            original = active.audit_event

            def fail(*a, original=original, **kw):
                result = original(*a, **kw)
                if a[4] == "ok":
                    raise ValueError("synthetic purge audit fault")
                return result

            with patch.object(active, "audit_event", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_purge_expired(**args)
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
                        "SELECT count(*) FROM audit_events WHERE operation='bsc_purge_expired' AND outcome='ok'"
                    ).fetchone()[0],
                    index,
                )
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 1})
            self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 1})

    def test_outer_rollback_preserves_projection_binding_request_and_audit(self):
        self.retire()
        args = {"request_id": "outer-purge"}
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with self.store.transaction():
                self.local.bsc_purge_expired(**args)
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
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_purge_expired' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.local.bsc_purge_expired(**args), {"purged_count": 1})

    def test_concurrent_direct_and_service_repeat_commit_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from palimpsest.client import LocalClient
        from palimpsest.service import Service
        from palimpsest.store import Store

        self.retire()
        barrier = Barrier(4)

        def write(index):
            store = Store(self.path)
            client = LocalClient(Service(store), self.identity) if index % 2 else store
            barrier.wait(timeout=10)
            return client.bsc_purge_expired(
                request_id="concurrent-purge",
                **({} if index % 2 else {"principal": self.identity}),
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write, range(4)))
        self.assertEqual(results, [{"purged_count": 1}] * 4)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id='concurrent-purge'"
                ).fetchone()[0],
                1,
            )
        self.assertEqual(
            self.snapshot(), {"bsc_projections": [], "bsc_source_bindings_v1": []}
        )

    def test_invalid_request_ids_refuse_before_cleanup(self):
        self.retire()
        before = self.snapshot()
        for value in ("", 7, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.bsc_purge_expired(request_id=value)
        self.assertEqual(self.snapshot(), before)

    def test_direct_receipt_public_replay_does_not_add_retroactive_audit(self):
        from contracts.operations import REGISTRY

        self.assertTrue(REGISTRY["bsc_purge_expired"].idempotent)
        self.retire()
        args = {"request_id": "direct-receipt"}
        first = self.store.bsc_purge_expired(**args, principal=self.identity)
        self.retire()
        before = self.snapshot()
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_purge_expired(**args), first)
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_purge_expired' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )

    def test_authenticated_http_actor_conflict_returns_409(self):
        from urllib.error import HTTPError

        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity
        from palimpsest.security import CredentialRegistry

        self.retire()
        client = self.remote()
        args = {"request_id": "http-purge"}
        self.assertEqual(client.bsc_purge_expired(**args), {"purged_count": 1})
        self.retire()
        before = self.snapshot()
        credential = CredentialRegistry(self.remote_store).provision(
            "other", "fixture", "global", "read-write"
        )
        other = RemoteClient(
            client.endpoint, credential["token"], Identity("other", "fixture", "global")
        )
        with self.assertRaises(HTTPError) as caught:
            other.bsc_purge_expired(**args)
        self.assertEqual(caught.exception.code, 409)
        caught.exception.close()
        self.assertEqual(self.snapshot(), before)

    def test_real_mcp_replay_keeps_later_projection_and_binding_until_new_call(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        first_row = self.project()
        later = self.project()
        self.store.bsc_invalidate_projection(projection_id=first_row["id"])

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
                        tools["memory_bsc_purge_expired"].inputSchema["properties"],
                    )
                    query = {"sequence": ["review", "approve"], "dimensions": 256}
                    observations.append(
                        await session.call_tool("memory_bsc_query_sequence", query)
                    )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_purge_expired", {"request_id": "mcp-purge"}
                        )
                    )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_invalidate_projection",
                            {"projection_id": later["id"]},
                        )
                    )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_purge_expired", {"request_id": "mcp-purge"}
                        )
                    )
                    with self.store._connection() as db:
                        self.assertIsNotNone(
                            db.execute(
                                "SELECT 1 FROM bsc_projections WHERE id=?",
                                (later["id"],),
                            ).fetchone()
                        )
                        self.assertIsNotNone(
                            db.execute(
                                "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                                (later["id"],),
                            ).fetchone()
                        )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_invalidate_projection",
                            {"request_id": "mcp-purge"},
                        )
                    )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_purge_expired", {"request_id": None}
                        )
                    )
                    observations.append(
                        await session.call_tool("memory_bsc_purge_expired", {})
                    )
                    observations.append(
                        await session.call_tool("memory_bsc_query_sequence", query)
                    )
            return observations

        results = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        for index in (0, 1, 2, 3, 5, 6, 7):
            self.assertFalse(results[index].isError, results[index])
        self.assertEqual(
            [row["id"] for row in json.loads(results[0].content[0].text)["results"]],
            [later["id"]],
        )
        for index in (1, 3, 5):
            self.assertEqual(
                json.loads(results[index].content[0].text), {"purged_count": 1}
            )
        self.assertTrue(results[4].isError)
        self.assertEqual(json.loads(results[6].content[0].text), {"purged_count": 0})
        self.assertEqual(json.loads(results[7].content[0].text), {"results": []})
        self.assertEqual(
            self.snapshot(), {"bsc_projections": [], "bsc_source_bindings_v1": []}
        )
