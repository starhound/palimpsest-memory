"""Original-result replay for explicit experimental document maintenance."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscRebuildReplayTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote

    def project(self):
        source = remember_verified(self.store, "Cedar review approve", "fixture")
        return self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=source["id"], dimensions=256
        )

    def snapshot(self):
        with self.store._connection() as db:
            return {
                table: [
                    tuple(row)
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in ("bsc_projections", "bsc_source_bindings_v1")
            }

    def test_direct_repeat_preserves_later_sources_documents_and_bindings(self):
        self.project()
        args = {"request_id": "rebuild-key", "principal": self.identity}
        first = self.store.bsc_rebuild_projections(**args)
        self.assertEqual(first, {"rebuilt_count": 1, "active_count": 1})
        later = self.project()
        self.store.bsc_invalidate_projection(projection_id=later["id"])
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET content='Changed source' WHERE id=?",
                (later["memory_id"],),
            )
        before = self.snapshot()
        self.assertEqual(self.store.bsc_rebuild_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id='rebuild-key'"
                ).fetchone()[0],
                1,
            )

    def test_public_and_direct_share_receipt_with_one_success_audit(self):
        self.project()
        args = {"request_id": "public-rebuild"}
        first = self.local.bsc_rebuild_projections(**args)
        self.assertEqual(first, {"rebuilt_count": 1, "active_count": 1})
        self.project()
        before = self.snapshot()
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_rebuild_projections(**args), first)
        self.assertEqual(
            self.store.bsc_rebuild_projections(**args, principal=self.identity), first
        )
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_rebuild_projections' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )

    def test_restart_replay_preserves_later_expired_binding_and_changed_document(self):
        from palimpsest.store import Store

        original = self.project()
        args = {"request_id": "restart-rebuild"}
        first = self.local.bsc_rebuild_projections(**args)
        later = self.project()
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE bsc_projections SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                (later["id"],),
            )
            db.execute(
                "UPDATE memories SET content='Changed original source' WHERE id=?",
                (original["memory_id"],),
            )
        before = self.snapshot()
        self.assertEqual(
            Store(self.path).bsc_rebuild_projections(**args, principal=self.identity),
            first,
        )
        self.assertEqual(self.remote().bsc_rebuild_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(
            self.local.bsc_rebuild_projections(),
            {"rebuilt_count": 2, "active_count": 2},
        )
        after = self.snapshot()
        self.assertNotEqual(after, before)
        self.assertEqual(len(after["bsc_source_bindings_v1"]), 1)
        self.assertEqual(self.local.bsc_rebuild_projections(**args), first)
        self.assertEqual(self.snapshot(), after)

    def test_changed_scope_hint_actor_store_scope_and_operation_conflict(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.identity import Identity
        from palimpsest.store import Store

        self.project()
        args = {"request_id": "bound-rebuild", "scope": "original-hint"}
        self.store.bsc_rebuild_projections(**args, principal=self.identity)
        later = self.project()
        self.store.bsc_invalidate_projection(projection_id=later["id"])
        before = self.snapshot()
        for scope in (None, "changed-hint"):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                self.store.bsc_rebuild_projections(
                    request_id=args["request_id"], scope=scope, principal=self.identity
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
                self.store.bsc_rebuild_projections(**args, principal=principal)
        for scope in ({"namespace": "other"}, {"workspace": "other"}):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                Store(self.path, **scope).bsc_rebuild_projections(
                    **args, principal=self.identity
                )
        with self.assertRaises(IdempotencyConflict):
            self.store.bsc_purge_expired(
                request_id=args["request_id"], principal=self.identity
            )
        self.assertEqual(self.snapshot(), before)

    def test_omitted_null_and_keyed_empty_counts_remain_historical(self):
        for index, client in enumerate((self.store, self.local, self.remote())):
            args = {"request_id": f"empty-{index}"}
            first = client.bsc_rebuild_projections(**args)
            self.assertEqual(
                first, {"rebuilt_count": index * 2, "active_count": index * 2}
            )
            for payload in ({}, {"request_id": None}):
                self.project()
                before = self.snapshot()
                self.assertEqual(client.bsc_rebuild_projections(**args), first)
                self.assertEqual(self.snapshot(), before)
                result = client.bsc_rebuild_projections(**payload)
                self.assertEqual(
                    result["rebuilt_count"],
                    len(self.snapshot()["bsc_source_bindings_v1"]),
                )
                self.assertEqual(result["rebuilt_count"], result["active_count"])
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE operation='bsc_rebuild_projections'"
                ).fetchone()[0],
                3,
            )

    def test_scope_hint_does_not_select_foreign_authority(self):
        from palimpsest.store import Store

        self.project()
        foreign = Store(self.path, namespace="foreign")
        source = remember_verified(foreign, "Foreign source", "fixture")
        foreign.bsc_put_sequence(
            ["foreign"], memory_id=source["id"], expires_at="2000-01-01T00:00:00Z"
        )
        before = self.snapshot()
        for index, client in enumerate((self.store, self.local, self.remote())):
            result = client.bsc_rebuild_projections(
                scope="foreign", request_id=f"hint-{index}"
            )
            self.assertEqual(result, {"rebuilt_count": 1, "active_count": 1})
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM bsc_projections WHERE namespace='foreign'"
                ).fetchone()[0],
                1,
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM bsc_projections WHERE namespace='foreign' AND kind='document'"
                ).fetchone()
            )
        self.assertEqual(
            self.snapshot()["bsc_source_bindings_v1"], before["bsc_source_bindings_v1"]
        )

    def test_receipt_append_failure_rolls_back_purge_documents_binding_and_request(
        self,
    ):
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
            retired = self.project()
            self.store.bsc_invalidate_projection(projection_id=retired["id"])
            args = {"request_id": f"receipt-fault-{index}"}
            before = self.snapshot()
            original = active._save_idempotent_result

            def fail(*a, original=original, **kw):
                original(*a, **kw)
                raise ValueError("synthetic rebuild receipt fault")

            with patch.object(active, "_save_idempotent_result", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_rebuild_projections(**args)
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
            first = client.bsc_rebuild_projections(**args)
            self.assertEqual(
                first, {"rebuilt_count": index + 1, "active_count": index + 1}
            )
            self.assertEqual(client.bsc_rebuild_projections(**args), first)

    def test_success_audit_append_failure_rolls_back_all_state(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        remote = self.remote()
        for index, (client, active) in enumerate(
            ((self.local, self.store), (remote, self.remote_store))
        ):
            retired = self.project()
            self.store.bsc_invalidate_projection(projection_id=retired["id"])
            args = {"request_id": f"audit-fault-{index}"}
            before = self.snapshot()
            original = active.audit_event

            def fail(*a, original=original, **kw):
                result = original(*a, **kw)
                if a[4] == "ok":
                    raise ValueError("synthetic rebuild audit fault")
                return result

            with patch.object(active, "audit_event", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_rebuild_projections(**args)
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
                        "SELECT count(*) FROM audit_events WHERE operation='bsc_rebuild_projections' AND outcome='ok'"
                    ).fetchone()[0],
                    index,
                )
            first = client.bsc_rebuild_projections(**args)
            self.assertEqual(
                first, {"rebuilt_count": index + 1, "active_count": index + 1}
            )
            self.assertEqual(client.bsc_rebuild_projections(**args), first)

    def test_outer_rollback_restores_documents_bindings_request_and_audit(self):
        retired = self.project()
        self.store.bsc_invalidate_projection(projection_id=retired["id"])
        args = {"request_id": "outer-rebuild"}
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with self.store.transaction():
                self.local.bsc_rebuild_projections(**args)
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
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_rebuild_projections' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.local.bsc_rebuild_projections(**args),
            {"rebuilt_count": 1, "active_count": 1},
        )

    def test_concurrent_direct_and_service_repeat_commit_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from palimpsest.client import LocalClient
        from palimpsest.service import Service
        from palimpsest.store import Store

        self.project()
        barrier = Barrier(4)

        def write(index):
            store = Store(self.path)
            client = LocalClient(Service(store), self.identity) if index % 2 else store
            barrier.wait(timeout=10)
            return client.bsc_rebuild_projections(
                request_id="concurrent-rebuild",
                **({} if index % 2 else {"principal": self.identity}),
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write, range(4)))
        self.assertEqual(results, [{"rebuilt_count": 1, "active_count": 1}] * 4)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id='concurrent-rebuild'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM bsc_projections WHERE kind='document'"
                ).fetchone()[0],
                1,
            )

    def test_invalid_request_and_scope_refuse_before_mutation(self):
        retired = self.project()
        self.store.bsc_invalidate_projection(projection_id=retired["id"])
        before = self.snapshot()
        for name in ("request_id", "scope"):
            for value in ("", 7, [], {}):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(ValueError),
                ):
                    self.store.bsc_rebuild_projections(**{name: value})
        self.assertEqual(self.snapshot(), before)

    def test_direct_receipt_public_replay_adds_no_retroactive_audit(self):
        from contracts.operations import REGISTRY

        self.assertTrue(REGISTRY["bsc_rebuild_projections"].idempotent)
        self.project()
        args = {"request_id": "direct-receipt"}
        first = self.store.bsc_rebuild_projections(**args, principal=self.identity)
        self.project()
        before = self.snapshot()
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_rebuild_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_rebuild_projections' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )

    def test_authenticated_http_changed_hint_and_actor_conflict_409(self):
        from urllib.error import HTTPError

        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity
        from palimpsest.security import CredentialRegistry

        self.project()
        client = self.remote()
        args = {"request_id": "http-rebuild", "scope": "original"}
        first = client.bsc_rebuild_projections(**args)
        self.assertEqual(first, {"rebuilt_count": 1, "active_count": 1})
        self.project()
        before = self.snapshot()
        credential = CredentialRegistry(self.remote_store).provision(
            "other", "fixture", "global", "read-write"
        )
        other = RemoteClient(
            client.endpoint, credential["token"], Identity("other", "fixture", "global")
        )
        for active, payload in ((other, args), (client, dict(args, scope="changed"))):
            with self.assertRaises(HTTPError) as caught:
                active.bsc_rebuild_projections(**payload)
            self.assertEqual(caught.exception.code, 409)
            caught.exception.close()
        self.assertEqual(self.snapshot(), before)

    def test_real_mcp_replay_preserves_later_rows_until_independent_call(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        original = self.project()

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
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    self.assertIn(
                        "request_id",
                        tools["memory_bsc_rebuild_projections"].inputSchema[
                            "properties"
                        ],
                    )

                    async def call(name, payload, error=False):
                        result = await session.call_tool(name, payload)
                        self.assertEqual(bool(result.isError), error, result)
                        return json.loads(result.content[0].text) if not error else None

                    query = {"sequence": ["review", "approve"], "dimensions": 256}
                    first_query = await call("memory_bsc_query_sequence", query)
                    self.assertEqual(
                        [r["id"] for r in first_query["results"]], [original["id"]]
                    )
                    args = {"request_id": "mcp-rebuild", "scope": "original"}
                    first = await call("memory_bsc_rebuild_projections", args)
                    self.assertEqual(first, {"rebuilt_count": 1, "active_count": 1})
                    later = self.project()
                    self.store.bsc_invalidate_projection(projection_id=later["id"])
                    before = self.snapshot()
                    self.assertEqual(
                        await call("memory_bsc_rebuild_projections", args), first
                    )
                    self.assertEqual(self.snapshot(), before)
                    await call(
                        "memory_bsc_rebuild_projections",
                        dict(args, scope="changed"),
                        True,
                    )
                    await call(
                        "memory_bsc_purge_expired", {"request_id": "mcp-rebuild"}, True
                    )
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual(
                        await call(
                            "memory_bsc_rebuild_projections", {"request_id": None}
                        ),
                        {"rebuilt_count": 2, "active_count": 2},
                    )
                    self.assertEqual(
                        await call("memory_bsc_rebuild_projections", {}),
                        {"rebuilt_count": 2, "active_count": 2},
                    )
                    self.assertEqual(
                        await call("memory_bsc_query_sequence", query), first_query
                    )
                    after = self.snapshot()
                    self.assertNotEqual(after, before)
                    self.assertEqual(len(after["bsc_source_bindings_v1"]), 1)
                    self.assertEqual(
                        await call("memory_bsc_rebuild_projections", args), first
                    )
                    self.assertEqual(self.snapshot(), after)

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
