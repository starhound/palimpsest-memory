"""Actual query-only search -> returned citation paths, never inferred traversal."""

import json
import unittest
from unittest.mock import patch

from tests import test_graph_subscriptions as fixtures


class SearchEvidenceActivityTests(unittest.TestCase):
    setUp = fixtures.GraphSubscriptionTests.setUp
    start_server = fixtures.GraphSubscriptionTests.start_server
    call = fixtures.GraphSubscriptionTests.call

    def open_evidence(self, server, query="Cobalt", token="synthetic-alice"):
        status, body = self.call(
            server,
            {
                "action": "open",
                "graph_args": {"query": query},
                "include_evidence": True,
            },
            token=token,
        )
        self.assertEqual(status, 200, body)
        return {
            "action": "poll",
            "subscription_id": body["result"]["subscription_id"],
            "graph_args": {"query": query},
        }

    def search(self, server, args=None, token="synthetic-alice"):
        return self.call(
            server,
            {"operation": "search", "args": args or {"query": "Cobalt"}},
            token=token,
            path="/v1/dispatch",
        )

    def test_actual_returned_citation_edge_matches_search_and_current_graph(self):
        server = self.start_server()
        poll = self.open_evidence(server)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        status, search = self.search(server)
        self.assertEqual(status, 200, search)
        self.assertEqual(
            [r["id"] for r in search["result"]["results"]], [self.row["id"]]
        )
        self.assertNotIn("activity", search)
        result = self.call(server, poll)[1]["result"]
        self.assertTrue(result["evidence_paths"])
        self.assertFalse(result["retrieval_paths"])
        (event,) = result["events"]
        self.assertEqual(event["operation_class"], "search")
        self.assertEqual(event["phase"], "returned_evidence")
        self.assertEqual(event["path_kind"], "returned_citation_not_traversal")
        self.assertFalse(event["mutation_committed"])
        self.assertFalse(event["retrieval_path"])
        (edge,) = event["edges"]
        graph = self.call(
            server,
            {"operation": "brain_map", "args": {"query": "Cobalt"}},
            path="/v1/dispatch",
        )[1]["result"]
        expected = next(e for e in graph["edges"] if e["relation"] == "provenance")
        self.assertEqual({k: edge[k] for k in expected}, expected)
        self.assertEqual(event["node_ids"], [edge["source"], edge["target"]])
        self.assertRegex(edge["evidence_binding"], r"^[0-9a-f]{64}$")
        serialized = json.dumps(event)
        for value in (
            self.row["id"],
            self.row["content"],
            "Cobalt",
            "synthetic-alice",
            "fixture",
        ):
            self.assertNotIn(value, serialized)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_disabled_observation_never_formats_search_results(self):
        server = self.start_server()
        with patch.object(server.graph_activity, "_evidence_edges") as formatter:
            status, body = self.search(server)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["results"])
        formatter.assert_not_called()

    def test_modes_defaults_query_policies_and_scope_are_not_silently_widened(self):
        server = self.start_server()
        for bad in (None, 0, 1, "true", []):
            status, body = self.call(
                server,
                {
                    "action": "open",
                    "graph_args": {"query": "Cobalt"},
                    "include_evidence": bad,
                },
            )
            self.assertEqual(status, 400, body)
        for graph_args in (
            {"query": "Cobalt", "include_bsc": True},
            {"query": "Cobalt", "limit": 1},
        ):
            self.assertEqual(
                self.call(
                    server,
                    {
                        "action": "open",
                        "graph_args": graph_args,
                        "include_evidence": True,
                    },
                )[0],
                400,
            )
        self.assertEqual(server.graph_activity.subscription_count, 0)
        default = self.call(
            server, {"action": "open", "graph_args": {"query": "Cobalt"}}
        )[1]["result"]
        poll = self.open_evidence(server)
        self.service.security.provision("bob", "test", "lab", token="synthetic-bob")
        for args, token, expected in (
            ({"query": "Cobalt"}, None, 401),
            ({"query": "Cobalt"}, "synthetic-wrong", 401),
            ({"query": "Cobalt", "workspace": "foreign"}, "synthetic-alice", 403),
            ({"query": "Cobalt", "limit": 1}, "synthetic-alice", 200),
            ({"query": "elsewherequasar"}, "synthetic-alice", 200),
            ({"query": "Cobalt"}, "synthetic-bob", 200),
        ):
            self.assertEqual(self.search(server, args, token)[0], expected)
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.search(server)
        self.assertEqual(
            self.call(server, {**poll, "subscription_id": default["subscription_id"]})[
                1
            ]["result"]["events"],
            [],
        )
        self.assertEqual(self.call(server, poll, token="synthetic-bob")[0], 404)
        self.assertEqual(
            self.call(server, {**poll, "graph_args": {"query": "different"}})[0], 400
        )
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)

    def test_content_and_provenance_bindings_are_rechecked_before_delivery(self):
        import copy

        server = self.start_server()
        poll = self.open_evidence(server)
        original = server.graph_activity.publish_search
        for field in ("content", "provenance_hash", "provenance_version"):

            def changed(principal, args, result, field=field):
                result = copy.deepcopy(result)
                result["results"][0][field] = "synthetic different selected evidence"
                original(principal, args, result)

            with patch.object(
                server.graph_activity, "publish_search", side_effect=changed
            ):
                self.assertEqual(self.search(server)[0], 200)
            result = self.call(server, poll)[1]["result"]
            self.assertEqual(result["events"], [])
            self.assertEqual(result["dropped_events"], 1)
            self.assertIn("visibility_changed", result["gap_reasons"])
        self.search(server)
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)

    def test_forget_suppresses_the_previously_returned_same_query_evidence(self):
        server = self.start_server()
        poll = self.open_evidence(server)
        self.search(server)
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)
        self.search(server)
        self.assertEqual(
            self.call(
                server,
                {"operation": "forget", "args": {"id": self.row["id"]}},
                path="/v1/dispatch",
            )[0],
            200,
        )
        result = self.call(server, poll)[1]["result"]
        self.assertEqual(result["events"], [])
        self.assertEqual(result["dropped_events"], 1)
        self.assertEqual(self.search(server)[1]["result"]["results"], [])
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])

    def test_sink_failure_preserves_success_and_original_refusal(self):
        server = self.start_server()
        poll = self.open_evidence(server)
        with patch.object(
            server.graph_activity,
            "publish_search",
            side_effect=RuntimeError("synthetic secret"),
        ):
            status, body = self.search(server)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["result"]["results"][0]["id"], self.row["id"])
            self.assertEqual(
                self.search(server, {"query": "Cobalt", "bogus": True})[0], 400
            )
        self.assertEqual(self.call(server, poll)[1]["result"]["events"], [])
        self.search(server)
        self.assertEqual(len(self.call(server, poll)[1]["result"]["events"]), 1)

    def test_revocation_after_revalidation_clears_queued_evidence(self):
        server = self.start_server()
        poll = self.open_evidence(server)
        self.search(server)
        original = server.RequestHandlerClass.service.dispatch

        def revoked(operation, arguments, **kwargs):
            result = original(operation, arguments, **kwargs)
            if operation == "search":
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE credentials SET revoked_at='2026-11-01T00:00:00Z'"
                    )
            return result

        with patch.object(
            server.RequestHandlerClass.service, "dispatch", side_effect=revoked
        ):
            status, body = self.call(server, poll)
        self.assertEqual(status, 401, body)
        self.assertEqual(server.graph_activity.subscription_count, 0)
        self.assertEqual(server.graph_activity.buffered_events, 0)
        self.assertNotIn("node_ids", json.dumps(body))

    def test_bounds_loss_logout_and_expiry_apply_to_evidence_paths(self):
        server = self.start_server()
        poll = self.open_evidence(server)
        clock = [100.0]
        with patch(
            "palimpsest.graph_activity.time.monotonic", side_effect=lambda: clock[0]
        ):
            for _ in range(18):
                self.assertEqual(self.search(server)[0], 200)
            self.assertEqual(server.graph_activity.buffered_events, 16)
            result = self.call(server, poll)[1]["result"]
            self.assertEqual(len(result["events"]), 16)
            self.assertEqual(result["dropped_events"], 2)
            self.assertIn("buffer_overflow", result["gap_reasons"])
            self.search(server)
            clock[0] = 111
            result = self.call(server, poll)[1]["result"]
            self.assertEqual(result["events"], [])
            self.assertEqual(result["dropped_events"], 1)
            self.assertIn("expired", result["gap_reasons"])
        self.search(server)
        self.assertEqual(self.call(server, {"action": "logout"})[0], 200)
        self.assertEqual(self.call(server, poll)[0], 404)
        self.assertEqual(server.graph_activity.buffered_events, 0)

    def test_concurrent_searches_resolve_every_request_without_cross_scope_fanout(self):
        from concurrent.futures import ThreadPoolExecutor

        server = self.start_server()
        poll = self.open_evidence(server)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(self.search, server) for _ in range(8)]
            results = [f.result(timeout=10) for f in futures]
        self.assertEqual([status for status, _ in results], [200] * 8)
        events = self.call(server, poll)[1]["result"]["events"]
        self.assertEqual(len(events), 8)
        self.assertEqual(len({event["id"] for event in events}), 8)
        self.assertEqual(
            len({event["edges"][0]["evidence_binding"] for event in events}), 1
        )
