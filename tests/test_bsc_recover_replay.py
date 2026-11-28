"""Original-result replay for explicit experimental projection recovery."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscRecoverReplayTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote

    def project(self, memory_id=None):
        row = self.store.bsc_put_sequence(
            ["review", "approve"], memory_id=memory_id, dimensions=256
        )
        self.store.bsc_invalidate_projection(projection_id=row["id"])
        return row

    def snapshot(self):
        with self.store._connection() as db:
            return {
                table: [
                    tuple(row)
                    for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
                ]
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                else None
                for table in ("bsc_projections", "bsc_source_bindings_v1")
            }

    def test_direct_repeat_preserves_original_count_and_later_invalidations(self):
        source = remember_verified(self.store, "Cedar review approve", "fixture")
        self.project(source["id"])
        args = dict(
            memory_id=source["id"], request_id="recover-key", principal=self.identity
        )
        first = self.store.bsc_recover_projections(**args)
        self.assertEqual(first, {"recovered_count": 1})
        self.assertEqual(self.store.bsc_recover_projections(**args), first)
        self.project(source["id"])
        before = self.snapshot()
        self.assertEqual(self.store.bsc_recover_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id='recover-key'"
                ).fetchone()[0],
                1,
            )

    def test_public_direct_share_receipt_and_exactly_one_success_audit(self):
        row = self.project()
        args = dict(projection_id=row["id"], request_id="public-recover")
        first = self.local.bsc_recover_projections(**args)
        self.assertEqual(first, {"recovered_count": 1})
        for client in (self.local, self.remote()):
            self.assertEqual(client.bsc_recover_projections(**args), first)
        self.assertEqual(
            self.store.bsc_recover_projections(**args, principal=self.identity), first
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_recover_projections' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )

    def test_changed_selector_actor_scope_and_operation_conflict(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.identity import Identity
        from palimpsest.store import Store

        projection = self.project()
        args = dict(projection_id=projection["id"], request_id="bound-invalidate")
        self.store.bsc_recover_projections(**args, principal=self.identity)
        before = self.snapshot()
        for changes in (
            {"projection_id": "missing"},
            {"memory_id": "missing"},
            {"projection_id": None},
        ):
            with self.subTest(changes=changes), self.assertRaises(IdempotencyConflict):
                self.store.bsc_recover_projections(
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
                self.store.bsc_recover_projections(**args, principal=principal)
        for scope in ({"namespace": "other"}, {"workspace": "other"}):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                Store(self.path, **scope).bsc_recover_projections(
                    **args, principal=self.identity
                )
        with self.assertRaises(IdempotencyConflict):
            self.store.bsc_put_sequence(
                ["review"], request_id=args["request_id"], principal=self.identity
            )
        self.assertEqual(self.snapshot(), before)

    def test_restart_replay_preserves_later_invalidations_and_never_recreates_purged(
        self,
    ):
        from palimpsest.store import Store

        source = remember_verified(self.store, "Cedar review approve", "fixture")
        original = self.project(source["id"])
        args = dict(memory_id=source["id"], request_id="restart-recover")
        first = self.local.bsc_recover_projections(**args)
        later = self.project(source["id"])
        before = self.snapshot()
        self.assertEqual(
            Store(self.path).bsc_recover_projections(**args, principal=self.identity),
            first,
        )
        self.assertEqual(self.remote().bsc_recover_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        recalled = self.local.bsc_query_sequence(["review", "approve"], dimensions=256)
        self.assertEqual([r["id"] for r in recalled], [original["id"]])
        self.store.bsc_invalidate_projection(projection_id=original["id"])
        self.store.bsc_purge_expired()
        self.assertEqual(self.local.bsc_recover_projections(**args), first)
        with self.store._connection() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM bsc_projections WHERE id IN (?,?)",
                    (original["id"], later["id"]),
                ).fetchone()
            )

    def test_selector_union_deduplicates_and_scope_remains_local(self):
        from palimpsest.store import Store

        source = remember_verified(self.store, "Cedar review approve", "fixture")
        one, two, untouched = (
            self.project(source["id"]),
            self.project(source["id"]),
            self.project(),
        )
        foreign_ids = []
        for scope in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            foreign = Store(self.path, **scope)
            row = foreign.bsc_put_sequence(
                ["review"], memory_id=source["id"], dimensions=256
            )
            foreign.bsc_invalidate_projection(projection_id=row["id"])
            foreign_ids.append(row["id"])
        args = dict(
            projection_id=one["id"], memory_id=source["id"], request_id="union-recover"
        )
        first = self.local.bsc_recover_projections(**args)
        self.assertEqual(first, {"recovered_count": 2})
        self.assertEqual(self.remote().bsc_recover_projections(**args), first)
        with self.store._connection() as db:
            statuses = dict(db.execute("SELECT id,status FROM bsc_projections"))
        for row in (one, two):
            self.assertEqual(statuses[row["id"]], "active")
        for ident in (untouched["id"], *foreign_ids):
            self.assertEqual(statuses[ident], "invalidated")

    def test_omitted_null_and_no_selector_preserve_existing_success(self):
        for index, client in enumerate((self.store, self.local, self.remote())):
            for keyed_null in (False, True):
                row = self.project()
                args = {"projection_id": row["id"]}
                if keyed_null:
                    args["request_id"] = None
                self.assertEqual(
                    client.bsc_recover_projections(**args), {"recovered_count": 1}
                )
                self.assertEqual(
                    client.bsc_recover_projections(**args), {"recovered_count": 0}
                )
            row = self.project()
            args = {"request_id": f"no-selector-{index}"}
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 0}
            )
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 0}
            )
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute(
                        "SELECT status FROM bsc_projections WHERE id=?", (row["id"],)
                    ).fetchone()[0],
                    "invalidated",
                )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE operation='bsc_recover_projections'"
                ).fetchone()[0],
                3,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_recover_projections' AND outcome='ok'"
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
                raise ValueError("synthetic recovery receipt fault")

            with patch.object(active, "_save_idempotent_result", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_recover_projections(**args)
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
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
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
                    raise ValueError("synthetic recovery audit fault")
                return result

            with patch.object(active, "audit_event", fail):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_recover_projections(**args)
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
                        "SELECT count(*) FROM audit_events WHERE operation='bsc_recover_projections' AND outcome='ok'"
                    ).fetchone()[0],
                    index,
                )
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )

    def test_outer_transaction_rollback_does_not_acknowledge_recovery(self):
        row = self.project()
        args = dict(projection_id=row["id"], request_id="outer-rollback")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with self.store.transaction():
                self.local.bsc_recover_projections(**args)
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
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_recover_projections' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.local.bsc_recover_projections(**args), {"recovered_count": 1}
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
                client.bsc_recover_projections(**args)
                if index % 2
                else store.bsc_recover_projections(**args, principal=self.identity)
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write, range(4)))
        self.assertEqual(results, [{"recovered_count": 1}] * 4)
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
                self.store.bsc_recover_projections(
                    projection_id=row["id"], request_id=value
                )
        self.assertEqual(self.snapshot(), before)

    def test_direct_receipt_public_replay_does_not_add_audit_and_defaults_match(self):
        from contracts.operations import REGISTRY

        self.assertTrue(REGISTRY["bsc_recover_projections"].idempotent)
        row = self.project()
        args = dict(projection_id=row["id"], request_id="direct-receipt")
        first = self.store.bsc_recover_projections(**args, principal=self.identity)
        self.assertEqual(
            self.local.bsc_recover_projections(**dict(args, memory_id=None)),
            first,
        )
        self.assertEqual(self.remote().bsc_recover_projections(**args), first)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_recover_projections' AND outcome='ok'"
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
        client.bsc_recover_projections(**args)
        security = CredentialRegistry(self.remote_store)
        credential = security.provision("other", "fixture", "global", "read-write")
        other = RemoteClient(
            client.endpoint, credential["token"], Identity("other", "fixture", "global")
        )
        before = self.snapshot()
        for target, payload in (
            (client, dict(args, memory_id="missing")),
            (other, args),
        ):
            with self.assertRaises(HTTPError) as caught:
                target.bsc_recover_projections(**payload)
            self.assertEqual(caught.exception.code, 409)
            caught.exception.close()
        self.assertEqual(self.snapshot(), before)

    def test_real_mcp_replay_later_invalidation_conflict_and_query_boundaries(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        source = remember_verified(self.store, "Cedar review approve", "fixture")
        row = self.project(source["id"])
        self.store.bsc_recover_projections(projection_id=row["id"])
        args = dict(memory_id=source["id"], request_id="mcp-recover")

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
                        tools["memory_bsc_recover_projections"].inputSchema[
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
                        [r["id"] for r in first_query["results"]], [row["id"]]
                    )
                    await call(
                        "memory_bsc_invalidate_projection", {"projection_id": row["id"]}
                    )
                    self.assertEqual(
                        await call("memory_bsc_query_sequence", query), {"results": []}
                    )
                    first = await call("memory_bsc_recover_projections", args)
                    self.assertEqual(first, {"recovered_count": 1})
                    self.assertEqual(
                        await call("memory_bsc_query_sequence", query), first_query
                    )
                    self.store.bsc_invalidate_projection(projection_id=row["id"])
                    self.project(source["id"])
                    before = self.snapshot()
                    self.assertEqual(
                        await call("memory_bsc_recover_projections", args), first
                    )
                    self.assertEqual(self.snapshot(), before)
                    await call(
                        "memory_bsc_recover_projections",
                        dict(args, projection_id="missing"),
                        True,
                    )
                    await call(
                        "memory_bsc_invalidate_projection",
                        {"request_id": args["request_id"]},
                        True,
                    )
                    self.assertEqual(
                        await call("memory_bsc_query_sequence", query), {"results": []}
                    )
                    self.assertEqual(
                        await call(
                            "memory_bsc_recover_projections",
                            dict(args, request_id=None),
                        ),
                        {"recovered_count": 2},
                    )
                    self.assertEqual(
                        await call(
                            "memory_bsc_recover_projections",
                            dict(args, request_id=None),
                        ),
                        {"recovered_count": 0},
                    )
                    self.assertEqual(
                        len(
                            (await call("memory_bsc_query_sequence", query))["results"]
                        ),
                        2,
                    )
                    self.store.forget(source["id"])
                    self.store.bsc_invalidate_projection(memory_id=source["id"])
                    self.assertEqual(
                        await call(
                            "memory_bsc_recover_projections",
                            dict(args, request_id=None),
                        ),
                        {"recovered_count": 2},
                    )
                    self.assertEqual(
                        await call("memory_bsc_query_sequence", query), {"results": []}
                    )

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))

    def test_recovery_cannot_revalidate_changed_or_expired_sources(self):
        for client in (self.local, self.remote()):
            source = remember_verified(self.store, "Cedar review approve", "fixture")
            row = self.project(source["id"])
            args = dict(projection_id=row["id"])
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )
            self.assertIn(
                row["id"],
                [
                    r["id"]
                    for r in client.bsc_query_sequence(
                        ["review", "approve"], dimensions=256
                    )
                ],
            )
            with self.store._connection(write=True) as db:
                db.execute(
                    "UPDATE memories SET content='Changed evidence' WHERE id=?",
                    (source["id"],),
                )
            self.store.bsc_invalidate_projection(**args)
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )
            self.assertNotIn(
                row["id"],
                [
                    r["id"]
                    for r in client.bsc_query_sequence(
                        ["review", "approve"], dimensions=256
                    )
                ],
            )
            with self.store._connection(write=True) as db:
                db.execute(
                    "UPDATE bsc_projections SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                    (row["id"],),
                )
            self.store.bsc_invalidate_projection(**args)
            self.assertEqual(
                client.bsc_recover_projections(**args), {"recovered_count": 1}
            )
            self.assertNotIn(
                row["id"],
                [
                    r["id"]
                    for r in client.bsc_query_sequence(
                        ["review", "approve"], dimensions=256
                    )
                ],
            )

    def test_keyed_empty_selection_stays_empty_after_later_matching_invalidation(self):
        source = remember_verified(self.store, "Cedar review approve", "fixture")
        args = dict(memory_id=source["id"], request_id="empty-selection")
        first = self.local.bsc_recover_projections(**args)
        self.assertEqual(first, {"recovered_count": 0})
        self.project(source["id"])
        before = self.snapshot()
        self.assertEqual(self.remote().bsc_recover_projections(**args), first)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(
            self.local.bsc_recover_projections(memory_id=source["id"]),
            {"recovered_count": 1},
        )
