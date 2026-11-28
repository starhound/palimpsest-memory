"""Opt-in content-free receipts through actual authenticated HTTP dispatch."""

import json
import unittest
from unittest.mock import patch

from tests import test_graph_subscriptions as fixtures


class LifecycleActivityTests(unittest.TestCase):
    setUp = fixtures.GraphSubscriptionTests.setUp
    start_server = fixtures.GraphSubscriptionTests.start_server
    call = fixtures.GraphSubscriptionTests.call

    def dispatch(self, server, operation, args, *, opted=True, token="synthetic-alice"):
        return self.call(
            server,
            {"operation": operation, "args": args},
            token=token,
            path="/v1/dispatch",
            headers={"X-Palimpsest-Activity": "lifecycle-v1"} if opted else {},
        )

    def test_new_commit_and_replay_are_distinct_content_free_receipts(self):
        server = self.start_server()
        args = {
            "content": "SYNTHETIC_PRIVATE_CONTENT",
            "source": "SYNTHETIC_SOURCE",
            "request_id": "SYNTHETIC_REQUEST",
        }
        status, first = self.dispatch(server, "remember", args)
        self.assertEqual(status, 200, first)
        self.assertIn("activity", first)
        self.assertEqual(
            first["activity"],
            {
                "version": "lifecycle-activity-v1",
                "operation": "remember",
                "request_accepted": True,
                "outcome": "returned",
                "commit_status": "committed_new",
                "mutation_committed": True,
                "node_events": False,
                "retrieval_path": False,
                "stream": False,
            },
        )
        status, replay = self.dispatch(server, "remember", args)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["result"], first["result"])
        self.assertEqual(replay["activity"]["commit_status"], "replayed")
        self.assertFalse(replay["activity"]["mutation_committed"])
        receipt = json.dumps(first["activity"])
        for value in (*args.values(), first["result"]["id"], self.principal.agent):
            self.assertNotIn(value, receipt)
        self.assertNotIn(
            "activity", self.dispatch(server, "remember", args, opted=False)[1]
        )

    def test_receipt_sink_failure_cannot_turn_a_commit_into_a_retryable_error(self):
        server = self.start_server()
        args = {
            "content": "PRIVATE_COMMITTED",
            "source": "fixture",
            "request_id": "receipt-failure",
        }
        with patch(
            "palimpsest.lifecycle_activity.receipt",
            side_effect=RuntimeError("PRIVATE_SINK"),
        ):
            status, body = self.dispatch(server, "remember", args)
            self.assertEqual(status, 200, body)
            self.assertNotIn("activity", body)
            conflict_status, conflict = self.dispatch(
                server, "remember", {**args, "content": "changed"}
            )
            self.assertEqual(conflict_status, 409, conflict)
            self.assertEqual(conflict["error"]["code"], "idempotency_conflict")
        self.assertEqual(
            self.store.inspect(body["result"]["id"], principal=self.principal)[
                "content"
            ],
            args["content"],
        )

    def test_audit_rollback_is_accepted_but_not_certified_as_committed(self):
        server = self.start_server()
        args = {
            "content": "PRIVATE_ROLLBACK",
            "source": "fixture",
            "request_id": "rollback-receipt",
        }
        with patch.object(
            server.RequestHandlerClass.service.store,
            "audit_event",
            side_effect=RuntimeError("PRIVATE_AUDIT"),
        ):
            status, body = self.dispatch(server, "remember", args)
        self.assertEqual(status, 500, body)
        self.assertEqual(body["activity"]["outcome"], "failed")
        self.assertTrue(body["activity"]["request_accepted"])
        self.assertEqual(body["activity"]["commit_status"], "not_observed")
        self.assertFalse(body["activity"]["mutation_committed"])
        self.assertNotIn("PRIVATE_", json.dumps(body))
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (args["request_id"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM memories WHERE content=?", (args["content"],)
                ).fetchone()[0],
                0,
            )
        status, recovered = self.dispatch(server, "remember", args)
        self.assertEqual(status, 200, recovered)
        self.assertTrue(recovered["activity"]["mutation_committed"])

    def test_correct_and_forget_report_only_new_commits_not_replays(self):
        server = self.start_server()
        corrected = {
            "id": self.row["id"],
            "content": "Cobalt reviewed correction",
            "source": "fixture",
            "request_id": "correct-receipt",
        }
        status, first = self.dispatch(server, "correct", corrected)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["activity"]["operation"], "correct")
        self.assertTrue(first["activity"]["mutation_committed"])
        status, replay = self.dispatch(server, "correct", corrected)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["result"], first["result"])
        self.assertEqual(replay["activity"]["commit_status"], "replayed")
        forget = {"id": first["result"]["id"], "request_id": "forget-receipt"}
        status, deleted = self.dispatch(server, "forget", forget)
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["activity"]["operation"], "forget")
        self.assertTrue(deleted["activity"]["mutation_committed"])
        status, replay = self.dispatch(server, "forget", forget)
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["result"], deleted["result"])
        self.assertEqual(replay["activity"]["commit_status"], "replayed")

    def test_auth_scope_validation_and_unsupported_operations_have_no_receipt(self):
        server = self.start_server()
        args = {"content": "PRIVATE_REFUSED", "source": "fixture"}
        for token in (None, "synthetic-wrong"):
            status, body = self.dispatch(server, "remember", args, token=token)
            self.assertEqual(status, 401, body)
            self.assertNotIn("activity", body)
        status, body = self.dispatch(
            server, "remember", {**args, "workspace": "foreign"}
        )
        self.assertEqual(status, 403, body)
        self.assertNotIn("activity", body)
        status, body = self.dispatch(server, "remember", {"source": "fixture"})
        self.assertEqual(status, 400, body)
        self.assertNotIn("activity", body)
        self.service.security.provision(
            "reader", "test", "lab", "agent", token="synthetic-reader"
        )
        status, body = self.dispatch(server, "remember", args, token="synthetic-reader")
        self.assertEqual(status, 403, body)
        self.assertNotIn("activity", body)
        for operation, arguments in (
            ("health", {}),
            ("brain_map", {"query": "Cobalt"}),
        ):
            status, body = self.dispatch(server, operation, arguments)
            self.assertEqual(status, 200, body)
            self.assertNotIn("activity", body)
        status, body = self.call(
            server,
            {"operation": "remember", "args": args},
            path="/v1/dispatch",
            headers={"X-Palimpsest-Activity": "PRIVATE_UNSUPPORTED"},
        )
        self.assertEqual(status, 400, body)
        self.assertNotIn("PRIVATE_", json.dumps(body))
        self.assertNotIn("activity", body)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM memories WHERE content=?", (args["content"],)
                ).fetchone()[0],
                0,
            )

    def test_caller_owned_transaction_is_pending_and_rollback_leaves_no_row(self):
        from palimpsest import lifecycle_activity as activity

        with self.assertRaisesRegex(RuntimeError, "outer rollback"):
            with self.store.transaction():
                with activity.capture() as state:
                    row = self.service.dispatch(
                        "remember",
                        {"content": "PRIVATE_OUTER", "source": "fixture"},
                        principal=self.principal,
                    )
                receipt = activity.receipt(state, "returned")
                self.assertEqual(receipt["commit_status"], "pending_outer_transaction")
                self.assertFalse(receipt["mutation_committed"])
                self.assertFalse(activity.active())
                raise RuntimeError("outer rollback")
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM memories WHERE id=?", (row["id"],)
                ).fetchone()[0],
                0,
            )
        self.assertFalse(activity.active())

    def test_disabled_metrics_still_observe_real_commit_without_replay_inflation(self):
        server = self.start_server()
        args = {
            "content": "PRIVATE_NO_METRICS",
            "source": "fixture",
            "request_id": "no-metrics",
        }
        with patch.object(
            server.RequestHandlerClass.service, "_service_metrics", return_value=None
        ):
            status, first = self.dispatch(server, "remember", args)
            self.assertEqual(status, 200, first)
            self.assertTrue(first["activity"]["mutation_committed"])
            status, second = self.dispatch(server, "remember", args)
            self.assertEqual(status, 200, second)
            self.assertEqual(second["activity"]["commit_status"], "replayed")

    def test_concurrent_retries_have_one_commit_and_context_isolation(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        args = {
            "content": "PRIVATE_CONCURRENT",
            "source": "fixture",
            "request_id": "concurrent-receipt",
        }
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(self.dispatch, server, "remember", args) for _ in range(8)
            ]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual([status for status, _ in results], [200] * 8)
        self.assertEqual(
            sum(body["activity"]["mutation_committed"] for _, body in results), 1
        )
        self.assertEqual(
            sum(body["activity"]["commit_status"] == "replayed" for _, body in results),
            7,
        )
        self.assertEqual(len({body["result"]["id"] for _, body in results}), 1)
        self.assertNotIn("activity", self.dispatch(server, "health", {})[1])

    def test_nested_capture_and_failed_collector_do_not_leak_or_break_mutation(self):
        from palimpsest import lifecycle_activity as activity

        class Broken(dict):
            def update(self, *args, **kwargs):
                raise RuntimeError("PRIVATE_OBSERVER")

        with activity.capture() as outer:
            activity.accepted("remember")
            with self.assertRaisesRegex(RuntimeError, "fixture refusal"):
                with activity.capture() as inner:
                    activity.accepted("forget")
                    raise RuntimeError("fixture refusal")
            self.assertEqual(activity.receipt(inner, "failed")["operation"], "forget")
            self.assertEqual(
                activity.receipt(outer, "returned")["operation"], "remember"
            )
        self.assertFalse(activity.active())
        with activity.capture():
            token = activity._current.set(Broken())
            try:
                row = self.service.dispatch(
                    "remember",
                    {"content": "PRIVATE_OBSERVER_SAFE", "source": "fixture"},
                    principal=self.principal,
                )
            finally:
                activity._current.reset(token)
        self.assertEqual(
            self.store.inspect(row["id"], principal=self.principal)["content"],
            "PRIVATE_OBSERVER_SAFE",
        )
        for state in (
            None,
            {},
            {"operation": "PRIVATE_OP"},
            {"operation": "remember", "commit_status": "PRIVATE_STATUS"},
        ):
            self.assertIsNone(activity.receipt(state, "returned"))
        self.assertIsNone(
            activity.receipt(
                {"operation": "remember", "commit_status": "not_observed"},
                "PRIVATE_OUTCOME",
            )
        )

    def test_empty_retention_execution_is_not_a_purged_record_claim(self):
        server = self.start_server()
        self.service.security.provision(
            "admin", "test", "lab", "admin", token="synthetic-admin"
        )
        status, preview = self.dispatch(
            server,
            "retention_preview",
            {"now": "2026-01-02T00:00:00Z"},
            token="synthetic-admin",
        )
        self.assertEqual(status, 200, preview)
        plan = preview["result"]
        args = {key: plan[key] for key in ("now", "policy_version", "preview_hash")}
        args.update(confirmed=True, request_id="retention-receipt")
        status, first = self.dispatch(
            server, "retention_execute", args, token="synthetic-admin"
        )
        self.assertEqual(status, 200, first)
        self.assertEqual(first["result"]["counts"]["local_payloads_purged"], 0)
        self.assertEqual(first["activity"]["operation"], "retention_execute")
        self.assertTrue(first["activity"]["mutation_committed"])
        status, replay = self.dispatch(
            server, "retention_execute", args, token="synthetic-admin"
        )
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["result"], first["result"])
        self.assertEqual(replay["activity"]["commit_status"], "replayed")

    def test_late_failure_retains_known_commit_without_certifying_response_success(
        self,
    ):
        server = self.start_server()
        service = server.RequestHandlerClass.service
        with patch.object(
            service.research,
            "invalidate_forgotten",
            side_effect=RuntimeError("PRIVATE_LATE_FAILURE"),
        ) as observer:
            status, body = self.dispatch(
                server, "forget", {"id": self.row["id"], "request_id": "late-failure"}
            )
        self.assertEqual(status, 500, body)
        observer.assert_called_once()
        self.assertEqual(body["activity"]["outcome"], "failed")
        self.assertEqual(body["activity"]["commit_status"], "committed_new")
        self.assertTrue(body["activity"]["mutation_committed"])
        self.assertNotIn("PRIVATE_", json.dumps(body))
        self.assertEqual(
            self.store.inspect(self.row["id"], principal=self.principal)["status"],
            "deleted",
        )
