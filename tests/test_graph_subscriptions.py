"""Authenticated, bounded HTTP pull subscriptions; no model/path telemetry."""

import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from adapters.global_http import serve
from tests import test_brain_map as fixtures


class GraphSubscriptionTests(unittest.TestCase):
    setUp = fixtures.BrainMapTests.setUp

    def start_server(self):
        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "graph"}):
            server = serve(self.store._path, "127.0.0.1", 0, "", workspace="lab")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)

        def cleanup():
            server.shutdown()
            thread.join(3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(cleanup)
        return server

    def call(
        self,
        server,
        body,
        token="synthetic-alice",
        path="/v1/graph-activity",
        headers=None,
    ):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": "Bearer " + token} if token else {}),
                **(headers or {}),
            },
        )
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_authenticated_open_poll_logout_invalidates_buffer(self):
        server = self.start_server()
        graph_args = {"query": "Cobalt"}
        self.assertEqual(
            self.call(server, {"action": "open", "graph_args": graph_args}, token=None)[
                0
            ],
            401,
        )
        status, opened = self.call(server, {"action": "open", "graph_args": graph_args})
        self.assertEqual(status, 200, opened)
        subscription_id = opened["result"]["subscription_id"]
        status, graph = self.call(
            server,
            {
                "operation": "brain_map",
                "args": {**graph_args, "include_activity": True},
            },
            path="/v1/dispatch",
        )
        self.assertEqual(status, 200, graph)
        (receipt,) = graph["result"]["activity"]["events"]
        poll = {
            "action": "poll",
            "subscription_id": subscription_id,
            "graph_args": graph_args,
        }
        status, result = self.call(server, poll)
        self.assertEqual(status, 200, result)
        result = result["result"]
        self.assertEqual(result["version"], "graph-subscription-v1")
        self.assertEqual(result["events"], [receipt])
        self.assertFalse(result["mutation_events"])
        self.assertFalse(result["retrieval_paths"])
        self.assertFalse(result["replay_supported"])
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.assertEqual(self.call(server, {"action": "logout"})[0], 200)
        self.assertEqual(self.call(server, poll)[0], 404)
        self.assertEqual(server.graph_activity.buffered_events, 0)
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_queue_overflow_expiry_and_reconnect_are_explicit_gaps(self):
        server = self.start_server()
        graph_args = {"query": "Cobalt"}
        clock = [100.0]
        with patch(
            "palimpsest.graph_activity.time.monotonic", side_effect=lambda: clock[0]
        ):
            status, opened = self.call(
                server, {"action": "open", "graph_args": graph_args}
            )
            self.assertEqual(status, 200, opened)
            ident = opened["result"]["subscription_id"]
            poll = {
                "action": "poll",
                "subscription_id": ident,
                "graph_args": graph_args,
            }
            receipts = []
            for _ in range(18):
                status, result = self.call(
                    server,
                    {
                        "operation": "brain_map",
                        "args": {**graph_args, "include_activity": True},
                    },
                    path="/v1/dispatch",
                )
                self.assertEqual(status, 200, result)
                receipts.extend(result["result"]["activity"]["events"])
            status, result = self.call(server, poll)
            self.assertEqual(status, 200, result)
            result = result["result"]
            self.assertEqual(result["events"], receipts[-16:])
            self.assertTrue(result["gap"])
            self.assertEqual(result["dropped_events"], 2)
            self.assertIn("buffer_overflow", result["gap_reasons"])
            self.assertFalse(result["history_complete"])
            self.assertEqual(result["delivery_semantics"], "consume_before_send")
            self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
            self.call(
                server,
                {
                    "operation": "brain_map",
                    "args": {**graph_args, "include_activity": True},
                },
                path="/v1/dispatch",
            )
            clock[0] = 111.0
            status, result = self.call(server, poll)
            self.assertEqual(status, 200, result)
            self.assertEqual(result["result"]["events"], [])
            self.assertIn("expired", result["result"]["gap_reasons"])
            clock[0] = 161.0
            self.assertEqual(self.call(server, poll)[0], 404)
            self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_revocation_during_poll_refuses_and_clears_all_owned_buffers(self):
        server = self.start_server()
        args = {"query": "Cobalt"}
        opened = self.call(server, {"action": "open", "graph_args": args})[1]["result"]
        self.call(
            server,
            {"operation": "brain_map", "args": {**args, "include_activity": True}},
            path="/v1/dispatch",
        )
        self.assertEqual(server.graph_activity.buffered_events, 1)
        original = server.RequestHandlerClass.service.dispatch

        def revoke_after_read(operation, arguments, **kwargs):
            result = original(operation, arguments, **kwargs)
            with self.store.transaction() as db:
                db.execute("UPDATE credentials SET revoked_at='2026-11-01T00:00:00Z'")
            return result

        with patch.object(
            server.RequestHandlerClass.service,
            "dispatch",
            side_effect=revoke_after_read,
        ):
            status, response = self.call(
                server,
                {
                    "action": "poll",
                    "subscription_id": opened["subscription_id"],
                    "graph_args": args,
                },
            )
        self.assertEqual(status, 401, response)
        self.assertNotIn("node_ids", json.dumps(response))
        self.assertEqual(server.graph_activity.buffered_events, 0)
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_logout_cancels_inflight_open_without_recreating_lease(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        entered, release = threading.Event(), threading.Event()
        original = server.RequestHandlerClass.service.dispatch

        def paused_read(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release was not signalled")
            return result

        with (
            patch.object(
                server.RequestHandlerClass.service, "dispatch", side_effect=paused_read
            ),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            future = executor.submit(
                self.call, server, {"action": "open", "graph_args": {"query": "Cobalt"}}
            )
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.call(server, {"action": "logout"})[0], 200)
            finally:
                release.set()
            status, result = future.result(timeout=5)
        self.assertEqual(status, 404, result)
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_independent_listeners_never_share_authentication_or_queues(self):
        from pathlib import Path

        first = self.start_server()
        args = {"query": "Cobalt"}
        opened = self.call(first, {"action": "open", "graph_args": args})[1]["result"]
        with patch.dict("os.environ", {"PALIMPSEST_NAMESPACE": "foreign"}):
            second = serve(
                Path(self.tmp.name) / "foreign.db",
                "127.0.0.1",
                0,
                "synthetic-foreign",
                workspace="foreign",
            )
        thread = threading.Thread(target=second.serve_forever, daemon=True)
        thread.start()
        try:
            status, result = self.call(
                first,
                {"operation": "brain_map", "args": {**args, "include_activity": True}},
                path="/v1/dispatch",
            )
            self.assertEqual(status, 200, result)
            poll = {
                "action": "poll",
                "subscription_id": opened["subscription_id"],
                "graph_args": args,
            }
            self.assertEqual(len(self.call(first, poll)[1]["result"]["events"]), 1)
            self.assertEqual(self.call(second, poll, token="synthetic-foreign")[0], 404)
            self.assertEqual(second.graph_activity.subscription_count, 0)
        finally:
            second.shutdown()
            thread.join(3)
            second.server_close()
            self.assertFalse(thread.is_alive())

    def test_subscription_validation_never_echoes_sensitive_rejected_fields(self):
        server = self.start_server()
        marker = "SYNTHETIC_PRIVATE_QUERY_DO_NOT_ECHO"
        status, body = self.call(
            server,
            {"action": "open", "graph_args": {"query": "Cobalt", marker: marker}},
        )
        self.assertEqual(status, 400, body)
        self.assertNotIn(marker, json.dumps(body))
        self.assertEqual(
            body["error"],
            {
                "code": "graph_subscription_failed",
                "message": "graph subscription request refused",
            },
        )
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_delayed_receipt_cannot_extend_its_display_expiry(self):
        import time

        server = self.start_server()
        args = {"query": "Cobalt"}
        opened = self.call(server, {"action": "open", "graph_args": args})[1]["result"]
        past = time.time() - 20
        with patch("palimpsest.brain_map.time.time", return_value=past):
            status, result = self.call(
                server,
                {"operation": "brain_map", "args": {**args, "include_activity": True}},
                path="/v1/dispatch",
            )
        self.assertEqual(status, 200, result)
        status, result = self.call(
            server,
            {
                "action": "poll",
                "subscription_id": opened["subscription_id"],
                "graph_args": args,
            },
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["result"]["events"], [])
        self.assertIn("expired", result["result"]["gap_reasons"])

    def test_credential_query_scope_and_current_visibility_fences(self):
        self.service.security.provision("bob", "test", "lab", token="synthetic-bob")
        server = self.start_server()
        args = {"query": "Cobalt"}
        opened = self.call(server, {"action": "open", "graph_args": args})[1]["result"]
        poll = {
            "action": "poll",
            "subscription_id": opened["subscription_id"],
            "graph_args": args,
        }
        self.call(
            server,
            {"operation": "brain_map", "args": {**args, "include_activity": True}},
            path="/v1/dispatch",
        )
        for token, expected in (
            (None, 401),
            ("synthetic-wrong", 401),
            ("synthetic-bob", 404),
        ):
            self.assertEqual(self.call(server, poll, token=token)[0], expected)
        self.assertEqual(
            self.call(server, {**poll, "graph_args": {"query": "unrelatedquasar"}})[0],
            400,
        )
        self.assertEqual(
            self.call(server, poll, headers={"X-Palimpsest-Workspace": "foreign"})[0],
            403,
        )
        self.assertEqual(server.graph_activity.buffered_events, 1)
        self.assertEqual(
            self.call(
                server,
                {"operation": "forget", "args": {"id": self.row["id"]}},
                path="/v1/dispatch",
            )[0],
            200,
        )
        status, body = self.call(server, poll)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["events"], [])
        self.assertIn("visibility_changed", body["result"]["gap_reasons"])
        self.assertNotIn(self.row["id"], json.dumps(body))
        with self.store.transaction() as db:
            db.execute(
                "UPDATE principals SET revoked_at='2026-11-01T00:00:00Z' WHERE agent='alice'"
            )
        self.assertEqual(self.call(server, poll)[0], 401)
        self.assertEqual(server.graph_activity.subscription_count, 0)

    def test_failed_open_and_optional_publish_failure_are_isolated(self):
        server = self.start_server()
        body = {"action": "open", "graph_args": {"query": "Cobalt"}}
        with patch.object(
            server.RequestHandlerClass.service,
            "dispatch",
            side_effect=RuntimeError("SENSITIVE_SYNTHETIC_FAILURE"),
        ):
            status, result = self.call(server, body)
        self.assertEqual(status, 500, result)
        self.assertNotIn("SENSITIVE", json.dumps(result))
        self.assertEqual(server.graph_activity.subscription_count, 0)
        self.assertEqual(self.call(server, body)[0], 200)
        with patch.object(
            server.graph_activity, "publish", side_effect=RuntimeError("sink failure")
        ):
            status, result = self.call(
                server,
                {
                    "operation": "brain_map",
                    "args": {"query": "Cobalt", "include_activity": True},
                },
                path="/v1/dispatch",
            )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["result"]["counts"]["nodes"], 3)

    def test_per_credential_and_total_capacity_bound_concurrent_owners(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        body = {"action": "open", "graph_args": {"query": "Cobalt"}}
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(lambda _: self.call(server, body), range(6)))
        self.assertEqual(
            sorted(status for status, _ in results), [200, 200, 200, 200, 400, 400]
        )
        for index in range(15):
            token = f"synthetic-owner-{index}"
            self.service.security.provision(f"owner{index}", "test", "lab", token=token)
            for _ in range(4):
                status, response = self.call(server, body, token=token)
                self.assertEqual(status, 200, response)
        self.assertEqual(server.graph_activity.subscription_count, 64)
        self.service.security.provision(
            "excess", "test", "lab", token="synthetic-excess"
        )
        self.assertEqual(self.call(server, body, token="synthetic-excess")[0], 400)
        self.assertEqual(server.graph_activity.subscription_count, 64)

    def test_byte_backpressure_bounds_large_real_graph_receipts(self):
        from tests.retention_fixtures import remember_verified

        for index in range(19):
            remember_verified(
                self.store,
                f"Cobalt reviewed item {index}",
                "fixture",
                entities=[f"entity{index}"],
            )
        server = self.start_server()
        args = {"query": "Cobalt", "limit": 20, "max_bytes": 50000}
        opened = self.call(server, {"action": "open", "graph_args": args})[1]["result"]
        for _ in range(8):
            status, graph = self.call(
                server,
                {"operation": "brain_map", "args": {**args, "include_activity": True}},
                path="/v1/dispatch",
            )
            self.assertEqual(status, 200, graph)
            self.assertEqual(graph["result"]["counts"]["nodes"], 60)
        status, body = self.call(
            server,
            {
                "action": "poll",
                "subscription_id": opened["subscription_id"],
                "graph_args": args,
            },
        )
        self.assertEqual(status, 200, body)
        result = body["result"]
        self.assertLessEqual(
            sum(len(json.dumps(e).encode()) for e in result["events"]), 32768
        )
        self.assertTrue(result["gap"])
        self.assertIn("buffer_overflow", result["gap_reasons"])
        self.assertTrue(result["events"])
        self.assertNotIn("Cobalt", json.dumps(result))

    def test_authentication_refusal_survives_optional_cleanup_failure(self):
        server = self.start_server()
        with patch.object(
            server.graph_activity,
            "invalidate_token",
            side_effect=RuntimeError("synthetic cleanup failure"),
        ):
            status, body = self.call(
                server, {"action": "logout"}, token="synthetic-wrong"
            )
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["code"], "unauthorized")
