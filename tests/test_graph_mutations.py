"""Opt-in committed corrections through real authenticated HTTP pull leases."""

import json
import unittest
from unittest.mock import patch

from tests import test_graph_subscriptions as fixtures


class GraphMutationTests(unittest.TestCase):
    setUp = fixtures.GraphSubscriptionTests.setUp
    start_server = fixtures.GraphSubscriptionTests.start_server
    call = fixtures.GraphSubscriptionTests.call

    def open_lease(
        self, server, *, query="Cobalt", token="synthetic-alice", mutations=True
    ):
        status, body = self.call(
            server,
            {
                "action": "open",
                "graph_args": {"query": query},
                **({"include_mutations": True} if mutations else {}),
            },
            token=token,
        )
        self.assertEqual(status, 200, body)
        return {
            "action": "poll",
            "subscription_id": body["result"]["subscription_id"],
            "graph_args": {"query": query},
        }

    def correct(
        self,
        server,
        *,
        content="Cobalt reviewed successor",
        request_id="correction-feed",
    ):
        args = {
            "id": self.row["id"],
            "content": content,
            "source": "synthetic-source",
            "request_id": request_id,
        }
        status, body = self.call(
            server, {"operation": "correct", "args": args}, path="/v1/dispatch"
        )
        self.assertEqual(status, 200, body)
        return args, body

    def test_committed_successor_is_delivered_once_and_matches_current_graph(self):
        server = self.start_server()
        poll = self.open_lease(server)
        args, first = self.correct(server)
        # Lease opt-in must not add a response-local receipt to ordinary clients.
        self.assertNotIn("activity", first)
        status, body = self.call(server, poll)
        self.assertEqual(status, 200, body)
        result = body["result"]
        self.assertTrue(result["mutation_events"])
        self.assertEqual(result["mutation_operations"], ["correct"])
        (event,) = result["events"]
        self.assertEqual(event["operation_class"], "correct")
        self.assertEqual(event["phase"], "committed_new")
        self.assertTrue(event["mutation_committed"])
        self.assertFalse(event["retrieval_path"])
        graph = self.call(
            server,
            {"operation": "brain_map", "args": {"query": "Cobalt"}},
            path="/v1/dispatch",
        )[1]["result"]
        node = next(
            n for n in graph["nodes"] if n.get("memory_id") == first["result"]["id"]
        )
        self.assertEqual(event["node_ids"], [node["id"]])
        for secret in (*args.values(), first["result"]["id"], "synthetic-alice"):
            self.assertNotIn(secret, json.dumps(event))
        self.assertEqual(
            self.call(
                server, {"operation": "correct", "args": args}, path="/v1/dispatch"
            )[0],
            200,
        )
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_default_and_other_credentials_never_receive_mutation_events(self):
        server = self.start_server()
        default = self.open_lease(server, mutations=False)
        self.service.security.provision("bob", "test", "lab", token="synthetic-bob")
        foreign = self.open_lease(server, token="synthetic-bob")
        unrelated = self.open_lease(server, query="unrelatedquasar")
        selected = self.open_lease(server)
        args, first = self.correct(server)
        for poll, token in ((default, "synthetic-alice"), (foreign, "synthetic-bob")):
            status, body = self.call(server, poll, token=token)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["result"]["events"], [])
        status, body = self.call(server, unrelated)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["events"], [])
        self.assertEqual(body["result"]["gap_reasons"], ["visibility_changed"])
        self.assertEqual(self.call(server, selected, token="synthetic-bob")[0], 404)
        self.assertEqual(len(self.call(server, selected)[1]["result"]["events"]), 1)
        # Changed-payload refusal is not a new committed event.
        status, body = self.call(
            server,
            {"operation": "correct", "args": {**args, "content": "changed"}},
            path="/v1/dispatch",
        )
        self.assertEqual(status, 409, body)
        self.assertNotIn("activity", body)
        self.assertEqual(self.call(server, selected)[1]["result"]["events"], [])
        self.assertEqual(
            self.store.inspect(first["result"]["id"], principal=self.principal)[
                "content"
            ],
            args["content"],
        )

    def test_append_then_failed_audit_rolls_back_without_a_node_event(self):
        server = self.start_server()
        poll = self.open_lease(server)
        store = server.RequestHandlerClass.service.store
        original = store.audit_event
        calls = []

        def append_then_fail(*args, **kwargs):
            calls.append(args[4])
            original(*args, **kwargs)
            raise RuntimeError("PRIVATE_AUDIT_FAILURE")

        args = {
            "id": self.row["id"],
            "content": "Cobalt failed correction",
            "source": "fixture",
            "request_id": "failed-correction",
        }
        with store._connection() as db:
            before = {
                t: db.execute("SELECT count(*) FROM " + t).fetchone()[0]
                for t in ("memories", "correction_events", "requests", "audit_events")
            }
        with patch.object(store, "audit_event", side_effect=append_then_fail):
            status, body = self.call(
                server, {"operation": "correct", "args": args}, path="/v1/dispatch"
            )
        self.assertEqual(status, 500, body)
        self.assertEqual(calls, ["ok", "error"])
        self.assertNotIn("PRIVATE_", json.dumps(body))
        with store._connection() as db:
            after = {
                t: db.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in before
            }
        # Existing correction failure auditing is separate from the rolled-back success audit.
        for table in ("memories", "correction_events", "requests"):
            self.assertEqual(after[table], before[table])
        self.assertEqual(after["audit_events"], before["audit_events"] + 1)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.assertEqual(
            store.inspect(self.row["id"], principal=self.principal)["status"], "active"
        )
        status, body = self.call(
            server, {"operation": "correct", "args": args}, path="/v1/dispatch"
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)

    def test_deleted_successor_and_revoked_lease_withhold_buffered_ids(self):
        server = self.start_server()
        poll = self.open_lease(server)
        _, first = self.correct(server)
        self.assertEqual(server.graph_activity.buffered_events, 1)
        self.assertEqual(
            self.call(
                server,
                {"operation": "forget", "args": {"id": first["result"]["id"]}},
                path="/v1/dispatch",
            )[0],
            200,
        )
        status, body = self.call(server, poll)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["events"], [])
        self.assertEqual(body["result"]["gap_reasons"], ["visibility_changed"])
        with self.store.transaction() as db:
            db.execute("UPDATE credentials SET revoked_at='2026-11-01T00:00:00Z'")
        self.assertEqual(self.call(server, poll)[0], 401)
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_optional_sink_failure_preserves_commit_and_original_conflict(self):
        server = self.start_server()
        poll = self.open_lease(server)
        with patch.object(
            server.graph_activity,
            "publish_mutation",
            side_effect=RuntimeError("PRIVATE_SINK"),
        ):
            args, first = self.correct(server)
            status, body = self.call(
                server,
                {"operation": "correct", "args": {**args, "content": "different"}},
                path="/v1/dispatch",
            )
        self.assertEqual(status, 409, body)
        self.assertNotIn("PRIVATE_", json.dumps(body))
        self.assertEqual(
            self.store.inspect(first["result"]["id"], principal=self.principal)[
                "content"
            ],
            args["content"],
        )
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_pending_outer_transaction_is_never_published(self):
        from palimpsest import lifecycle_activity

        server = self.start_server()
        poll = self.open_lease(server)
        with self.assertRaisesRegex(RuntimeError, "rollback outer"):
            with self.store.transaction():
                with lifecycle_activity.capture() as state:
                    successor = self.service.dispatch(
                        "correct",
                        {
                            "id": self.row["id"],
                            "content": "Cobalt pending",
                            "source": "fixture",
                        },
                        principal=self.principal,
                    )
                self.assertEqual(state["commit_status"], "pending_outer_transaction")
                server.graph_activity.publish_mutation(self.principal, state, successor)
                self.assertEqual(server.graph_activity.buffered_events, 0)
                raise RuntimeError("rollback outer")
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_mutation_opt_in_refuses_nonbooleans_before_reserving_a_lease(self):
        server = self.start_server()
        for value in (None, 1, "true", [], {}):
            status, body = self.call(
                server,
                {
                    "action": "open",
                    "graph_args": {"query": "Cobalt"},
                    "include_mutations": value,
                },
            )
            self.assertEqual(status, 400, body)
            self.assertEqual(server.graph_activity.subscription_count, 0)
        poll = self.open_lease(server, mutations=False)
        result = self.call(server, poll)[1]["result"]
        self.assertFalse(result["mutation_events"])
        self.assertNotIn("mutation_operations", result)

    def test_concurrent_retries_produce_one_retained_commit(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        poll = self.open_lease(server)
        args = {
            "id": self.row["id"],
            "content": "Cobalt concurrent successor",
            "source": "fixture",
            "request_id": "concurrent-feed",
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(
                    self.call,
                    server,
                    {"operation": "correct", "args": args},
                    path="/v1/dispatch",
                )
                for _ in range(8)
            ]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual([s for s, _ in results], [200] * 8)
        self.assertEqual(len({b["result"]["id"] for _, b in results}), 1)
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_correction_queue_overflow_visibility_and_expiry_keep_exact_gaps(self):
        server = self.start_server()
        clock = [100.0]
        with patch(
            "palimpsest.graph_activity.time.monotonic", side_effect=lambda: clock[0]
        ):
            poll = self.open_lease(server)
            for i in range(18):
                _, result = self.correct(
                    server, content=f"Cobalt successor {i}", request_id=f"chain-{i}"
                )
                self.row = result["result"]
            body = self.call(server, poll)[1]["result"]
            self.assertEqual(len(body["events"]), 1)
            self.assertEqual(body["dropped_events"], 17)
            self.assertEqual(
                body["gap_reasons"], ["buffer_overflow", "visibility_changed"]
            )
            _, _ = self.correct(server, request_id="expiry-feed")
            clock[0] = 111.0
            body = self.call(server, poll)[1]["result"]
            self.assertEqual(body["events"], [])
            self.assertEqual(body["dropped_events"], 1)
            self.assertEqual(body["gap_reasons"], ["expired"])

    def test_revocation_racing_nonempty_mutation_poll_clears_lease(self):
        server = self.start_server()
        poll = self.open_lease(server)
        self.correct(server)
        self.assertEqual(server.graph_activity.buffered_events, 1)
        original = server.RequestHandlerClass.service.dispatch

        def revoke_after_read(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.store.transaction() as db:
                db.execute("UPDATE credentials SET revoked_at='2026-11-01T00:00:00Z'")
            return result

        with patch.object(
            server.RequestHandlerClass.service,
            "dispatch",
            side_effect=revoke_after_read,
        ):
            status, body = self.call(server, poll)
        self.assertEqual(status, 401, body)
        self.assertNotIn("node_ids", json.dumps(body))
        self.assertEqual(server.graph_activity.buffered_events, 0)
        self.assertEqual(server.graph_activity.subscription_count, 0)
