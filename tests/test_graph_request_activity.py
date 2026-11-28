"""Accepted request attempts are not committed mutations or retrieval paths."""

import json
import unittest
from unittest.mock import patch

from tests import test_graph_subscriptions as fixtures


class GraphRequestActivityTests(unittest.TestCase):
    setUp = fixtures.GraphSubscriptionTests.setUp
    start_server = fixtures.GraphSubscriptionTests.start_server
    call = fixtures.GraphSubscriptionTests.call

    def lease(self, server, **modes):
        status, body = self.call(
            server, {"action": "open", "graph_args": {"query": "Cobalt"}, **modes}
        )
        self.assertEqual(status, 200, body)
        return {
            "action": "poll",
            "subscription_id": body["result"]["subscription_id"],
            "graph_args": {"query": "Cobalt"},
        }

    def correction(self):
        return {
            "id": self.row["id"],
            "content": "Cobalt reviewed request successor",
            "source": "SYNTHETIC_SOURCE",
            "request_id": "SYNTHETIC_REQUEST",
        }

    def dispatch(self, server, operation, args, **kwargs):
        return self.call(
            server,
            {"operation": operation, "args": args},
            path="/v1/dispatch",
            **kwargs,
        )

    def test_failed_audit_observes_admission_without_certifying_commit(self):
        server = self.start_server()
        poll = self.lease(server, include_requests=True, include_mutations=True)
        store = server.RequestHandlerClass.service.store
        args = self.correction()
        original = store.audit_event
        attempts = []

        def append_then_fail(*a, **kw):
            attempts.append(a[4])
            original(*a, **kw)
            raise RuntimeError("PRIVATE_AUDIT")

        with store._connection() as db:
            before = {
                t: db.execute("SELECT count(*) FROM " + t).fetchone()[0]
                for t in ("memories", "correction_events", "requests")
            }
        with patch.object(store, "audit_event", side_effect=append_then_fail):
            status, body = self.dispatch(server, "correct", args)
        self.assertEqual(status, 500, body)
        self.assertEqual(attempts, ["ok", "error"])
        with store._connection() as db:
            self.assertEqual(
                {
                    t: db.execute("SELECT count(*) FROM " + t).fetchone()[0]
                    for t in before
                },
                before,
            )
        status, body = self.call(server, poll)
        self.assertEqual(status, 200, body)
        result = body["result"]
        self.assertEqual(result["request_operations"], ["correct", "forget"])
        self.assertTrue(result["request_events"])
        (event,) = result["events"]
        self.assertEqual(event["phase"], "request_accepted")
        self.assertEqual(event["operation_class"], "correct")
        self.assertEqual(event["commit_observation"], "not_observed")
        self.assertEqual(event["outcome"], "failed")
        self.assertTrue(event["observed_after_dispatch"])
        self.assertFalse(event["mutation_committed"])
        self.assertFalse(event["retrieval_path"])
        graph = self.dispatch(server, "brain_map", {"query": "Cobalt"})[1]["result"]
        node = next(n for n in graph["nodes"] if n.get("memory_id") == self.row["id"])
        self.assertEqual(event["node_ids"], [node["id"]])
        for value in (*args.values(), "synthetic-alice", "PRIVATE_AUDIT"):
            self.assertNotIn(value, json.dumps(event))
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.assertEqual(self.dispatch(server, "correct", args)[0], 200)
        status, body = self.call(server, poll)
        self.assertEqual(status, 200, body)
        (commit,) = body["result"]["events"]
        self.assertEqual(commit["phase"], "committed_new")
        self.assertTrue(commit["mutation_committed"])
        self.assertEqual(body["result"]["gap_reasons"], ["visibility_changed"])

    def test_response_failure_does_not_duplicate_the_admitted_request(self):
        server = self.start_server()
        poll = self.lease(server, include_requests=True, include_mutations=True)
        handler = server.RequestHandlerClass
        original = handler._json
        failures = []

        def failed_response(instance, status, payload):
            if instance.path == "/v1/dispatch" and status == 200 and not failures:
                failures.append(True)
                raise RuntimeError("PRIVATE_RESPONSE_FAULT")
            return original(instance, status, payload)

        with patch.object(handler, "_json", new=failed_response):
            status, body = self.dispatch(server, "correct", self.correction())
        self.assertEqual(status, 500, body)
        self.assertEqual(failures, [True])
        self.assertNotIn("PRIVATE_", json.dumps(body))
        self.assertEqual(server.graph_activity.buffered_events, 2)
        result = self.call(server, poll)[1]["result"]
        self.assertEqual(len(result["events"]), 1)
        self.assertTrue(result["events"][0]["mutation_committed"])
        self.assertEqual(result["dropped_events"], 1)

    def test_modes_defaults_auth_scope_and_pre_admission_refusals(self):
        server = self.start_server()
        for bad in (None, 1, "true", [], {}):
            status, body = self.call(
                server,
                {
                    "action": "open",
                    "graph_args": {"query": "Cobalt"},
                    "include_requests": bad,
                },
            )
            self.assertEqual(status, 400, body)
            self.assertEqual(server.graph_activity.subscription_count, 0)
        default = self.lease(server)
        opted = self.lease(server, include_requests=True)
        self.service.security.provision(
            "reader", "test", "lab", "agent", token="synthetic-reader"
        )
        for token, args, expected in (
            (None, self.correction(), 401),
            ("synthetic-wrong", self.correction(), 401),
            ("synthetic-reader", self.correction(), 403),
            ("synthetic-alice", {**self.correction(), "workspace": "foreign"}, 403),
            ("synthetic-alice", {"id": self.row["id"]}, 400),
        ):
            status, body = self.dispatch(server, "correct", args, token=token)
            self.assertEqual(status, expected, body)
            self.assertEqual(server.graph_activity.buffered_events, 0)
        result = self.call(server, default)[1]["result"]
        self.assertNotIn("request_events", result)
        self.assertEqual(self.call(server, opted)[1]["result"]["events"], [])

    def test_default_foreign_query_and_ownership_never_reveal_attempts(self):
        server = self.start_server()
        default = self.lease(server)
        selected = self.lease(server, include_requests=True)
        self.service.security.provision(
            "bob", "test", "lab", "read-write", token="synthetic-bob"
        )
        status, opened = self.call(
            server,
            {
                "action": "open",
                "graph_args": {"query": "Cobalt"},
                "include_requests": True,
            },
            token="synthetic-bob",
        )
        self.assertEqual(status, 200, opened)
        foreign = {**selected, "subscription_id": opened["result"]["subscription_id"]}
        status, opened = self.call(
            server,
            {
                "action": "open",
                "graph_args": {"query": "unrelatedquasar"},
                "include_requests": True,
            },
        )
        self.assertEqual(status, 200, opened)
        unrelated = {
            **selected,
            "subscription_id": opened["result"]["subscription_id"],
            "graph_args": {"query": "unrelatedquasar"},
        }
        store = server.RequestHandlerClass.service.store
        with patch.object(
            store, "audit_event", side_effect=RuntimeError("PRIVATE_AUDIT")
        ):
            self.assertEqual(
                self.dispatch(server, "correct", self.correction())[0], 500
            )
        self.assertEqual(self.call(server, default)[1]["result"]["events"], [])
        self.assertEqual(
            self.call(server, foreign, token="synthetic-bob")[1]["result"]["events"], []
        )
        self.assertEqual(self.call(server, selected, token="synthetic-bob")[0], 404)
        self.assertEqual(
            self.call(server, selected, headers={"X-Palimpsest-Workspace": "foreign"})[
                0
            ],
            403,
        )
        self.assertEqual(
            self.call(server, {**selected, "graph_args": {"query": "foreign"}})[0], 400
        )
        result = self.call(server, unrelated)[1]["result"]
        self.assertEqual(result["events"], [])
        self.assertEqual(result["gap_reasons"], ["visibility_changed"])
        self.assertEqual(len(self.call(server, selected)[1]["result"]["events"]), 1)
        # Service admission is NOT ownership: an admitted foreign target is never exposed.
        status, body = self.dispatch(
            server, "forget", {"id": self.row["id"]}, token="synthetic-bob"
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"]["message"], "memory not available")
        result = self.call(server, foreign, token="synthetic-bob")[1]["result"]
        self.assertEqual(result["events"], [])
        self.assertEqual(result["gap_reasons"], ["visibility_changed"])

    def test_forget_replay_cannot_resurrect_deleted_target(self):
        server = self.start_server()
        poll = self.lease(server, include_requests=True)
        args = {"id": self.row["id"], "request_id": "forget-request-observation"}
        first = self.dispatch(server, "forget", args)
        second = self.dispatch(server, "forget", args)
        self.assertEqual(first[0], 200, first)
        self.assertEqual(second, first)
        self.assertEqual(server.graph_activity.buffered_events, 2)
        with server.graph_activity._lock:
            sub = server.graph_activity._subscriptions[poll["subscription_id"]]
            events = [e for e, _ in sub["events"]]
        self.assertEqual(
            [e["commit_observation"] for e in events], ["committed_new", "replayed"]
        )
        self.assertTrue(all(not e["mutation_committed"] for e in events))
        self.assertEqual(
            self.store.inspect(self.row["id"], principal=self.principal)["status"],
            "deleted",
        )
        result = self.call(server, poll)[1]["result"]
        self.assertEqual(result["events"], [])
        self.assertEqual(result["dropped_events"], 2)
        self.assertEqual(result["gap_reasons"], ["visibility_changed"])

    def test_sink_failure_preserves_commit_conflict_and_single_attempt(self):
        server = self.start_server()
        poll = self.lease(server, include_requests=True)
        args = self.correction()
        with patch.object(
            server.graph_activity,
            "publish_request",
            side_effect=RuntimeError("PRIVATE_SINK"),
        ) as sink:
            status, body = self.dispatch(server, "correct", args)
            self.assertEqual(status, 200, body)
            self.assertEqual(sink.call_count, 1)
            self.assertEqual(
                self.store.inspect(body["result"]["id"], principal=self.principal)[
                    "content"
                ],
                args["content"],
            )
            status, refused = self.dispatch(
                server, "correct", {**args, "content": "changed"}
            )
            self.assertEqual(status, 409, refused)
            self.assertEqual(refused["error"]["code"], "idempotency_conflict")
            self.assertEqual(sink.call_count, 2)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.assertEqual(
            self.dispatch(server, "correct", args)[1]["result"], body["result"]
        )

    def test_concurrent_failed_attempts_keep_context_and_exact_bounds(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        poll = self.lease(server, include_requests=True)
        store = server.RequestHandlerClass.service.store
        with patch.object(
            store, "audit_event", side_effect=RuntimeError("PRIVATE_AUDIT")
        ):
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [
                    pool.submit(
                        self.dispatch,
                        server,
                        "correct",
                        {**self.correction(), "request_id": f"failed-request-{i}"},
                    )
                    for i in range(18)
                ]
                results = [f.result(timeout=15) for f in futures]
        self.assertEqual([s for s, _ in results], [500] * 18)
        result = self.call(server, poll)[1]["result"]
        self.assertEqual(len(result["events"]), 16)
        self.assertEqual(len({e["id"] for e in result["events"]}), 16)
        self.assertEqual(result["dropped_events"], 2)
        self.assertEqual(result["gap_reasons"], ["buffer_overflow"])
        self.assertTrue(
            all(e["commit_observation"] == "not_observed" for e in result["events"])
        )
        with store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM correction_events").fetchone()[0], 0
            )
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_expiry_revocation_and_logout_clear_request_buffers(self):
        server = self.start_server()
        store = server.RequestHandlerClass.service.store
        clock = [100.0]
        with patch(
            "palimpsest.graph_activity.time.monotonic", side_effect=lambda: clock[0]
        ):
            poll = self.lease(server, include_requests=True)
            with patch.object(
                store, "audit_event", side_effect=RuntimeError("PRIVATE_AUDIT")
            ):
                self.assertEqual(
                    self.dispatch(server, "correct", self.correction())[0], 500
                )
            self.assertEqual(server.graph_activity.buffered_events, 1)
            clock[0] = 111.0
            result = self.call(server, poll)[1]["result"]
            self.assertEqual(result["events"], [])
            self.assertEqual(result["dropped_events"], 1)
            self.assertEqual(result["gap_reasons"], ["expired"])
            with patch.object(
                store, "audit_event", side_effect=RuntimeError("PRIVATE_AUDIT")
            ):
                self.dispatch(server, "correct", self.correction())
            original = server.RequestHandlerClass.service.dispatch

            def revoke_after_read(*args, **kwargs):
                result = original(*args, **kwargs)
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE credentials SET revoked_at='2026-11-01T00:00:00Z'"
                    )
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
        # Fresh independent credential still has ordinary authenticated logout semantics.
        self.service.security.provision(
            "fresh", "test", "lab", "read-write", token="synthetic-fresh"
        )
        status, body = self.call(
            server,
            {
                "action": "open",
                "graph_args": {"query": "Cobalt"},
                "include_requests": True,
            },
            token="synthetic-fresh",
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self.call(server, {"action": "logout"}, token="synthetic-fresh")[0], 200
        )
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_no_interested_lease_skips_node_formatting(self):
        server = self.start_server()
        self.lease(server)
        with patch("palimpsest.graph_activity.uuid.uuid4") as identifier:
            server.graph_activity.publish_request(
                self.principal,
                {"operation": "correct", "commit_status": "not_observed"},
                self.correction(),
                "failed",
            )
        identifier.assert_not_called()
        self.assertEqual(server.graph_activity.buffered_events, 0)

    def test_pending_outer_transaction_is_admission_not_a_committed_event(self):
        from palimpsest import lifecycle_activity

        server = self.start_server()
        poll = self.lease(server, include_requests=True, include_mutations=True)
        with self.assertRaisesRegex(RuntimeError, "outer rollback"):
            with self.store.transaction():
                with lifecycle_activity.capture() as state:
                    result = self.service.dispatch(
                        "correct", self.correction(), principal=self.principal
                    )
                self.assertEqual(state["commit_status"], "pending_outer_transaction")
                server.graph_activity.publish_request(
                    self.principal, state, self.correction(), "returned"
                )
                server.graph_activity.publish_mutation(self.principal, state, result)
                raise RuntimeError("outer rollback")
        result = self.call(server, poll)[1]["result"]
        (event,) = result["events"]
        self.assertEqual(event["phase"], "request_accepted")
        self.assertEqual(event["commit_observation"], "pending_outer_transaction")
        self.assertFalse(event["mutation_committed"])
        self.assertEqual(
            self.store.inspect(self.row["id"], principal=self.principal)["status"],
            "active",
        )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM correction_events").fetchone()[0], 0
            )
