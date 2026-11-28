"""Replay contracts for the explicit experimental sequence producer."""

import unittest

from tests import test_bsc_source_admission as fixtures
from tests.retention_fixtures import remember_verified


class BscSequenceReplayTests(unittest.TestCase):
    setUp = fixtures.BscSourceAdmissionTests.setUp
    remote = fixtures.BscSourceAdmissionTests.remote

    def payload(self, request_id="sequence-key"):
        source = remember_verified(self.store, "Cedar owner Mira", "fixture")
        return dict(
            items=["review", "approve"],
            memory_id=source["id"],
            dimensions=256,
            request_id=request_id,
        )

    def counts(self):
        with self.store._connection() as db:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            return tuple(
                db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                if table in tables
                else 0
                for table in ("bsc_projections", "bsc_source_bindings_v1", "requests")
            )

    def test_direct_keyed_repeat_returns_original_with_one_binding(self):
        args = self.payload()
        first = self.store.bsc_put_sequence(**args, principal=self.identity)
        counts = self.counts()
        self.assertEqual(
            self.store.bsc_put_sequence(**args, principal=self.identity), first
        )
        self.assertEqual(self.counts(), counts)
        self.assertEqual(counts[:2], (1, 1))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                1,
            )

    def test_public_and_direct_calls_share_actor_bound_replay(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.client import LocalClient
        from palimpsest.identity import Identity
        from palimpsest.service import Service

        args = self.payload()
        first = self.local.bsc_put_sequence(**args)
        counts = self.counts()
        for client in (self.local, self.remote()):
            with self.subTest(client=type(client).__name__):
                self.assertEqual(client.bsc_put_sequence(**args), first)
        self.assertEqual(
            self.store.bsc_put_sequence(**args, principal=self.identity), first
        )
        self.assertEqual(self.counts(), counts)
        other = LocalClient(Service(self.store), Identity("other", "fixture", "global"))
        with self.assertRaises(IdempotencyConflict):
            other.bsc_put_sequence(**args)
        self.assertEqual(self.counts(), counts)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_put_sequence' AND outcome='ok'"
                ).fetchone()[0],
                1,
            )

    def test_changed_payload_actor_and_scope_conflict_without_mutation(self):
        from contracts.operations import IdempotencyConflict
        from palimpsest.identity import Identity
        from palimpsest.store import Store

        args = self.payload()
        self.store.bsc_put_sequence(**args, principal=self.identity)
        counts = self.counts()
        variants = (
            {"items": ["approve", "review"]},
            {"items": ["review", "decline"]},
            {"items": ["review", "approve", "publish"]},
            {"memory_id": "missing"},
            {"dimensions": 512},
            {"expires_at": "2999-01-01T00:00:00Z"},
        )
        for changes in variants:
            with self.subTest(changes=changes), self.assertRaises(IdempotencyConflict):
                self.store.bsc_put_sequence(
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
                self.store.bsc_put_sequence(**args, principal=principal)
        for scope in ({"namespace": "foreign"}, {"workspace": "foreign"}):
            with self.subTest(scope=scope), self.assertRaises(IdempotencyConflict):
                Store(self.path, **scope).bsc_put_sequence(
                    **args, principal=self.identity
                )
        self.assertEqual(self.counts(), counts)

    def test_restart_replays_original_without_reviving_invalidated_projection(self):
        from palimpsest.store import Store

        args = self.payload()
        first = self.store.bsc_put_sequence(**args, principal=self.identity)
        self.store.bsc_invalidate_projection(projection_id=first["id"])
        counts = self.counts()
        reopened = Store(self.path)
        self.assertEqual(
            reopened.bsc_put_sequence(**args, principal=self.identity), first
        )
        self.assertEqual(self.counts(), counts)
        self.assertEqual(
            reopened.bsc_query_sequence(["review", "approve"], dimensions=256),
            [],
        )
        self.store.bsc_purge_expired()
        self.assertEqual(
            reopened.bsc_put_sequence(**args, principal=self.identity), first
        )
        self.assertEqual(self.counts()[:2], (0, 0))

    def test_omitted_and_null_request_ids_keep_normal_success(self):
        args = self.payload(None)
        omitted = {k: v for k, v in args.items() if k != "request_id"}
        results = []
        for client in (self.store, self.local, self.remote()):
            results.append(client.bsc_put_sequence(**omitted))
            results.append(client.bsc_put_sequence(**args))
        self.assertEqual(len({row["id"] for row in results}), 6)
        self.assertEqual(self.counts()[:2], (6, 6))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE operation='bsc_put_sequence'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_put_sequence' AND outcome='ok'"
                ).fetchone()[0],
                4,
            )

    def test_projection_binding_and_request_failures_roll_back_then_same_key_recovers(
        self,
    ):
        from unittest.mock import patch
        from urllib.error import HTTPError

        from palimpsest import bsc_source_binding

        args = self.payload()
        remote = self.remote()
        clients = (
            (self.store, self.store),
            (self.local, self.store),
            (remote, self.remote_store),
        )
        for index, (client, active) in enumerate(clients):
            for stage in ("binding", "request"):
                key_args = dict(args, request_id=f"rollback-{index}-{stage}")
                counts = self.counts()
                original = (
                    bsc_source_binding.capture
                    if stage == "binding"
                    else active._save_idempotent_result
                )

                def fail_after_write(*a, original=original, **kw):
                    original(*a, **kw)
                    raise ValueError("synthetic sequence persistence fault")

                target = (
                    patch("palimpsest.bsc_source_binding.capture", fail_after_write)
                    if stage == "binding"
                    else patch.object(
                        active, "_save_idempotent_result", fail_after_write
                    )
                )
                with target:
                    with self.assertRaises((ValueError, HTTPError)) as caught:
                        client.bsc_put_sequence(**key_args)
                    if isinstance(caught.exception, HTTPError):
                        self.assertEqual(caught.exception.code, 400)
                        caught.exception.close()
                self.assertEqual(self.counts(), counts)
                first = client.bsc_put_sequence(**key_args)
                self.assertEqual(client.bsc_put_sequence(**key_args), first)
                self.assertEqual(self.counts(), tuple(n + 1 for n in counts))

    def test_service_audit_failure_rolls_back_projection_binding_and_request(self):
        from unittest.mock import patch
        from urllib.error import HTTPError

        args = self.payload()
        remote = self.remote()
        for index, (client, active) in enumerate(
            ((self.local, self.store), (remote, self.remote_store))
        ):
            counts = self.counts()
            original = active.audit_event

            def fail_success(*a, original=original, **kw):
                result = original(*a, **kw)
                if a[4] == "ok":
                    raise ValueError("synthetic sequence audit fault")
                return result

            key_args = dict(args, request_id=f"audit-rollback-{index}")
            with patch.object(active, "audit_event", fail_success):
                with self.assertRaises((ValueError, HTTPError)) as caught:
                    client.bsc_put_sequence(**key_args)
                if isinstance(caught.exception, HTTPError):
                    self.assertEqual(caught.exception.code, 400)
                    caught.exception.close()
            self.assertEqual(self.counts(), counts)
            with self.store._connection() as db:
                self.assertEqual(
                    db.execute(
                        "SELECT count(*) FROM audit_events WHERE operation='bsc_put_sequence' AND outcome='ok'"
                    ).fetchone()[0],
                    index,
                )
            first = client.bsc_put_sequence(**key_args)
            self.assertEqual(client.bsc_put_sequence(**key_args), first)

    def test_caller_transaction_rollback_does_not_certify_a_projection(self):
        args = self.payload()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with self.store.transaction():
                self.local.bsc_put_sequence(**args)
                raise ValueError("outer rollback")
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM bsc_projections").fetchone()[0], 0
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                0,
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
                ).fetchone()
            )
        first = self.local.bsc_put_sequence(**args)
        self.assertEqual(self.local.bsc_put_sequence(**args), first)

    def test_real_mcp_repeat_conflict_and_unkeyed_success(self):
        import asyncio
        import json
        import os
        import sys
        from pathlib import Path

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = self.payload()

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
                    self.assertIn("memory_bsc_put_sequence", names)
                    for payload in (
                        args,
                        args,
                        dict(args, items=["review", "decline"]),
                        dict(args, request_id=None),
                    ):
                        observations.append(
                            await session.call_tool("memory_bsc_put_sequence", payload)
                        )
                    observations.append(
                        await session.call_tool(
                            "memory_bsc_query_sequence",
                            {
                                "sequence": ["review", "approve"],
                                "dimensions": 256,
                            },
                        )
                    )
            return observations

        results = asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        for index in (0, 1, 3, 4):
            self.assertFalse(results[index].isError, results[index])
        first = json.loads(results[0].content[0].text)
        self.assertEqual(json.loads(results[1].content[0].text), first)
        self.assertTrue(results[2].isError)
        self.assertNotEqual(json.loads(results[3].content[0].text)["id"], first["id"])
        recalled = json.loads(results[4].content[0].text)["results"]
        self.assertEqual(len(recalled), 2)
        self.assertTrue(all(row["score"] == 1.0 for row in recalled))
        self.assertTrue(all(row["items"] == args["items"] for row in recalled))
        self.assertEqual(
            {row["id"] for row in recalled},
            {first["id"], json.loads(results[3].content[0].text)["id"]},
        )
        self.assertEqual(self.counts()[:2], (2, 2))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                1,
            )

    def test_authenticated_http_changed_payload_and_actor_return_conflict(self):
        from urllib.error import HTTPError

        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity
        from palimpsest.security import CredentialRegistry

        args = self.payload()
        client = self.remote()
        client.bsc_put_sequence(**args)
        counts = self.counts()
        security = CredentialRegistry(self.remote_store)
        credential = security.provision("other", "fixture", "global", "read-write")
        other = RemoteClient(
            client.endpoint, credential["token"], Identity("other", "fixture", "global")
        )
        for target, payload in (
            (client, dict(args, items=["review", "decline"])),
            (other, args),
        ):
            with self.assertRaises(HTTPError) as caught:
                target.bsc_put_sequence(**payload)
            self.assertEqual(caught.exception.code, 409)
            caught.exception.close()
            self.assertEqual(self.counts(), counts)

    def test_concurrent_direct_and_service_repeat_commit_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from palimpsest.client import LocalClient
        from palimpsest.service import Service
        from palimpsest.store import Store

        args = self.payload()
        barrier = Barrier(4)

        def write(index):
            store = Store(self.path)
            client = LocalClient(Service(store), self.identity) if index % 2 else store
            barrier.wait(timeout=10)
            return (
                client.bsc_put_sequence(**args)
                if index % 2
                else store.bsc_put_sequence(**args, principal=self.identity)
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(write, range(4)))
        self.assertEqual(len(results), 4)
        self.assertTrue(all(row == results[0] for row in results))
        self.assertEqual(self.counts()[:2], (1, 1))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                1,
            )

    def test_invalid_request_ids_refuse_before_projection_write(self):
        args = self.payload()
        for value in ("", 7, [], {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.bsc_put_sequence(**dict(args, request_id=value))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM bsc_projections").fetchone()[0], 0
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
                ).fetchone()
            )

    def test_contract_advertises_replay_and_normalizes_omitted_defaults(self):
        from contracts.operations import REGISTRY

        self.assertTrue(REGISTRY["bsc_put_sequence"].idempotent)
        args = self.payload()
        first = self.local.bsc_put_sequence(**args)
        explicit = dict(args, expires_at=None)
        self.assertEqual(
            self.local.service.dispatch(
                "bsc_put_sequence", explicit, principal=self.identity
            ),
            first,
        )
        self.assertEqual(
            self.store.bsc_put_sequence(**explicit, principal=self.identity), first
        )

    def test_existing_order_vector_and_default_semantics_remain_explicit(self):
        import json

        from palimpsest.holographic import encode_sequence

        args = {"items": ["révision", "approve"], "request_id": "default-space"}
        first = self.local.bsc_put_sequence(**args)
        self.assertEqual(first["dimensions"], 8192)
        self.assertEqual(
            self.store.bsc_put_sequence(
                **dict(args, dimensions=8192, memory_id=None, expires_at=None),
                principal=self.identity,
            ),
            first,
        )
        self.assertEqual(
            first["vector_hex"], f"{encode_sequence(args['items']):02048x}"
        )
        # Direct Store historically supports integer vectors as well as symbols.
        vector_args = {
            "items": [1, 2, "review"],
            "dimensions": 256,
            "request_id": "vector-items",
        }
        vector = self.store.bsc_put_sequence(**vector_args)
        self.assertEqual(
            vector["vector_hex"], f"{encode_sequence(vector_args['items'], 256):064x}"
        )
        self.assertEqual(json.loads(vector["sequence_json"]), vector_args["items"])
        self.assertEqual(self.store.bsc_put_sequence(**vector_args), vector)

    def test_direct_receipt_public_replay_does_not_add_success_audit(self):
        from contracts.operations import IdempotencyConflict

        args = self.payload()
        first = self.store.bsc_put_sequence(**args, principal=self.identity)
        self.assertEqual(self.local.bsc_put_sequence(**args), first)
        self.assertEqual(self.remote().bsc_put_sequence(**args), first)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit_events WHERE operation='bsc_put_sequence' AND outcome='ok'"
                ).fetchone()[0],
                0,
            )
        counts = self.counts()
        with self.assertRaises(IdempotencyConflict):
            self.store.bsc_put_association(
                "Cedar",
                "owner",
                "Mira",
                request_id=args["request_id"],
                principal=self.identity,
            )
        self.assertEqual(self.counts(), counts)
