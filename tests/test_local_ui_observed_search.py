"""Actual authenticated viewer observation; no producer/receipt mocks."""

import json
import unittest

from tests import test_local_ui_context
from tests.retention_fixtures import remember_verified


class ObservedSearchViewerTests(unittest.TestCase):
    setUp = test_local_ui_context.ProjectContextTests.setUp
    client = test_local_ui_context.ProjectContextTests.client

    def test_one_search_returns_actual_evidence_and_closes_only_its_lease(self):
        with self.client() as (call, viewer, backend, engine):
            store = engine.RequestHandlerClass.service.store
            row = remember_verified(
                store, "Cobalt reviewed atlas", "fixture", entities=["Cobalt"]
            )
            remember_verified(
                store,
                "Cobalt hidden private",
                "fixture",
                visibility="private",
                owner_agent="bob",
                owner_deployment="foreign",
            )
            body = {"query": "Cobalt"}
            self.assertEqual(call(body, "/api/brain-observe")[0], 401)
            self.assertEqual(call({"code": viewer.code}, "/api/login")[0], 200)
            status, out = call(body, "/api/brain-observe")
            self.assertEqual(status, 200, out)
            self.assertEqual(out["version"], "brain-observation-v1")
            graph, activity = out["graph"], out["activity"]
            self.assertEqual(
                [n["memory_id"] for n in graph["nodes"] if n["type"] == "memory"],
                [row["id"]],
            )
            self.assertEqual(len(activity["events"]), 1)
            event = activity["events"][0]
            self.assertEqual(event["phase"], "returned_evidence")
            self.assertEqual(event["path_kind"], "returned_citation_not_traversal")
            self.assertEqual(event["operation_class"], "search")
            self.assertFalse(event["retrieval_path"])
            self.assertFalse(activity["retrieval_paths"])
            edge = event["edges"][0]
            self.assertTrue(
                any(
                    all(
                        e[k] == edge[k]
                        for k in ("source", "target", "relation", "basis")
                    )
                    for e in graph["edges"]
                )
            )
            self.assertEqual(set(event["node_ids"]), {edge["source"], edge["target"]})
            self.assertGreater(event["expires_at"], event["occurred_at"])
            self.assertNotIn("hidden private", json.dumps(out))
            self.assertNotIn("Cobalt", json.dumps(activity))
            self.assertEqual(engine.graph_activity.subscription_count, 0)
            # This operation must not use credential-wide logout to clean up.
            other = backend.graph_activity(
                {"action": "open", "graph_args": body, "include_evidence": True}
            )
            self.assertEqual(call(body, "/api/brain-observe")[0], 200)
            self.assertEqual(engine.graph_activity.subscription_count, 1)
            backend.graph_activity(
                {
                    "action": "close",
                    "subscription_id": other["subscription_id"],
                    "graph_args": body,
                }
            )
            self.assertEqual(engine.graph_activity.subscription_count, 0)
            self.assertEqual(
                call({"query": "unrelatedquasar"}, "/api/brain-observe")[1]["activity"][
                    "events"
                ],
                [],
            )

    def test_refused_payloads_and_failed_search_do_not_leak_or_leave_a_lease(self):
        from unittest.mock import patch

        with self.client() as (call, viewer, backend, engine):
            call({"code": viewer.code}, "/api/login")
            for body in (
                {"query": ""},
                {"query": "x" * 201},
                {"query": []},
                {"query": "Cobalt", "workspace": "foreign"},
                {"query": "Cobalt", "include_bsc": True},
                {"query": "Cobalt", "subscription_id": "0" * 32},
            ):
                self.assertEqual(call(body, "/api/brain-observe")[0], 400)
            self.assertEqual(engine.graph_activity.subscription_count, 0)
            original = backend._call
            calls = []

            def fail_search(operation, args):
                calls.append(operation)
                if operation == "search":
                    raise RuntimeError("SENSITIVE_INTERNAL_CONTENT")
                return original(operation, args)

            with patch.object(backend, "_call", side_effect=fail_search):
                self.assertEqual(
                    call({"query": "Cobalt"}, "/api/brain-observe"),
                    (503, {"error": "observed search unavailable; no activity loaded"}),
                )
            self.assertEqual(calls, ["search"])
            self.assertEqual(engine.graph_activity.subscription_count, 0)
            self.assertEqual(call({"query": "Cobalt"}, "/api/brain-observe")[0], 200)

    def test_exact_close_reauthorizes_credential_and_query_without_closing_others(self):
        from adapters.local_ui import Backend, SettingsRefusal

        with self.client() as (_call, _viewer, backend, engine):
            args = {"query": "Cobalt"}
            lease = backend.graph_activity({"action": "open", "graph_args": args})
            body = {
                "action": "close",
                "subscription_id": lease["subscription_id"],
                "graph_args": args,
            }
            principal = engine.RequestHandlerClass.service.security
            principal.provision(
                "another", "fixture", "global", "admin", token="foreign-fixture-token"
            )
            other = Backend(backend.endpoint, "foreign-fixture-token")
            with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
                other.graph_activity(body)
            with self.assertRaises(SettingsRefusal):
                backend.graph_activity({**body, "graph_args": {"query": "other"}})
            self.assertEqual(engine.graph_activity.subscription_count, 1)
            self.assertEqual(backend.graph_activity(body), {"closed": True})
            self.assertEqual(engine.graph_activity.subscription_count, 0)

    def test_session_revocation_during_observation_refuses_the_entire_snapshot(self):
        from unittest.mock import patch

        with self.client() as (call, viewer, backend, engine):
            call({"code": viewer.code}, "/api/login")
            original = backend.observe_search

            def revoke_after_read(query):
                result = original(query)
                with viewer.lock:
                    viewer.sessions.clear()
                return result

            with patch.object(backend, "observe_search", side_effect=revoke_after_read):
                self.assertEqual(
                    call({"query": "Cobalt"}, "/api/brain-observe"),
                    (401, {"error": "login required"}),
                )
            self.assertEqual(engine.graph_activity.subscription_count, 0)
