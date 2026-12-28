import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry

from palimpsest.cognition import Native
from palimpsest.domains.cognition.evidence_hierarchy import Limits
from palimpsest.domains.cognition.orchestration import coordinate
from palimpsest.store import Store


class Source:
    def __init__(self):
        self.calls = []
        self.authorized = True

    def select(self, query, budget):
        self.calls.append((query, budget["max_ids"]))
        if query == "missing":
            return {"refs": [], "truncation": "none"}
        return {"refs": [{"id": query, "revision": "r1"}], "truncation": "none"}

    def revalidate(self, selection):
        return {"status": "ok" if self.authorized else "selection_unavailable"}


class OrchestrationTests(unittest.TestCase):
    def test_shared_budget_fair_routes_dedup_and_final_authorization(self):
        source = Source()
        graph = {
            "incident": {"id": "incident", "scope": "s", "revision": "r1", "citation": "I-1", "children": ["correction"]},
            "correction": {"id": "correction", "scope": "s", "revision": "r1", "citation": "C-2", "children": ["current"]},
            "current": {"id": "current", "scope": "s", "revision": "r1", "citation": "N-3", "children": []},
        }
        # The injected authorized route selections define the only permissible roots.
        source.select = lambda query, budget: {"refs": [{"id": "incident", "revision": "r1"}], "truncation": "none"}
        result = coordinate(source, [
            {"name": "history", "query": "earlier incident"},
            {"name": "episode", "query": "correction"},
            {"name": "current", "query": "current evidence"},
        ], graph=graph, scope="s", revisions={k: "r1" for k in graph},
            recheck=lambda item: item["revision"], budget=4, opted_in=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual([x["citation"] for x in result["evidence"]], ["I-1", "C-2", "N-3"])
        self.assertEqual(result["coverage"], {"history": "complete", "episode": "complete", "current": "complete"})
        source.authorized = False
        result = coordinate(source, [{"name": "history", "query": "earlier incident"}],
            graph=graph, scope="s", revisions={k: "r1" for k in graph},
            recheck=lambda item: item["revision"], budget=4, opted_in=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["evidence"], [])

    def test_opt_out_and_no_answer_are_unsupported(self):
        source = Source()
        result = coordinate(source, [{"name": "history", "query": "missing"}],
            graph={}, scope="s", revisions={}, recheck=lambda item: item["revision"], budget=2)
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(coordinate(source, [], graph={}, scope="s", revisions={},
            recheck=lambda item: item["revision"], budget=2, opted_in=False)["status"], "unsupported")

    def test_empty_response_includes_serialized_budget_cost(self):
        import json
        for routes in ([], [{"name": "history", "query": "missing"}]):
            with self.subTest(routes=routes):
                kwargs = dict(graph={}, scope="s", revisions={}, recheck=lambda _: None,
                              budget=2, opted_in=True)
                result = coordinate(Source(), routes, **kwargs)
                size = len(json.dumps(result, separators=(",", ":")).encode())
                self.assertGreaterEqual(result["budget"]["bytes_used"], size)
                small = coordinate(Source(), routes, limits=Limits(bytes=80), **kwargs)
                self.assertEqual(small["status"], "unavailable")

    def test_cancellation_is_propagated(self):
        event = threading.Event()
        event.set()
        result = coordinate(Source(), [{"name": "history", "query": "earlier"}],
            graph={}, scope="s", revisions={}, recheck=lambda item: item["revision"],
            budget=2, cancellation=event, opted_in=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["evidence"], [])

    def test_opt_in_is_required_by_default_and_truthy_non_boolean_is_rejected(self):
        source = Source()
        route = [{"name": "history", "query": "earlier"}]
        kwargs = dict(graph={}, scope="s", revisions={},
                      recheck=lambda item: item["revision"], budget=2)
        result = coordinate(source, route, **kwargs)
        self.assertEqual(result["status"], "unsupported")
        result = coordinate(source, route, **kwargs, opted_in=1)
        self.assertEqual(result["status"], "unsupported")
        self.assertEqual(source.calls, [])

    def test_per_route_selection_budget_is_capped_at_32(self):
        source = Source()
        coordinate(source, [{"name": "history", "query": "earlier"}],
            graph={}, scope="s", revisions={}, recheck=lambda item: item["revision"],
            budget=100, limits=Limits(candidates=100), opted_in=True)
        self.assertEqual(source.calls, [("earlier", 32)])

    def test_remaining_deadline_is_passed_to_hierarchy_traversal(self):
        source = Source()
        clock = [10.0]
        captured = {}
        def traverse_stub(graph, roots, *, scope, limits, now, revisions):
            captured["limits"] = limits
            return {"evidence": [], "partial": False}
        with patch("palimpsest.domains.cognition.orchestration.traverse", traverse_stub):
            result = coordinate(source, [{"name": "history", "query": "incident"}],
                graph={}, scope="s", revisions={"incident": "r1"},
                recheck=lambda item: item["revision"], budget=1,
                limits=Limits(timeout_ms=1000), deadline=10.75,
                now=lambda: clock[0], opted_in=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(captured["limits"].timeout_ms, 750)


    def test_budget_one_never_dispatches_a_second_route_and_marks_omission(self):
        source = Source()
        result = coordinate(source, [
            {"name": "first", "query": "first"},
            {"name": "second", "query": "second"},
        ], graph={"first": {"id": "first", "scope": "s", "revision": "r1",
                            "citation": "F-1", "children": []}},
            scope="s", revisions={"first": "r1", "second": "r1"},
            recheck=lambda item: item["revision"], budget=1, opted_in=True)
        self.assertEqual(source.calls, [("first", 1)])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["coverage"], {"first": "complete", "second": "unavailable"})

    def test_cancellation_during_final_authorization_withholds_delivery(self):
        event = threading.Event()
        source = Source()
        def cancel_on_revalidate(_selection):
            event.set()
            return {"status": "ok"}
        source.revalidate = cancel_on_revalidate
        result = coordinate(source, [{"name": "history", "query": "incident"}],
            graph={"incident": {"id": "incident", "scope": "s", "revision": "r1",
                                "citation": "I-1", "children": []}},
            scope="s", revisions={"incident": "r1"},
            recheck=lambda item: item["revision"], budget=1, cancellation=event,
            opted_in=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["evidence"], [])

    def test_duplicate_route_candidates_still_consume_shared_budget(self):
        source = Source()
        result = coordinate(source, [
            {"name": "history", "query": "incident"},
            {"name": "episode", "query": "incident"},
            {"name": "current", "query": "incident"},
        ], graph={"incident": {"id": "incident", "scope": "s", "revision": "r1",
                              "citation": "I-1", "children": []}},
            scope="s", revisions={"incident": "r1"},
            recheck=lambda item: item["revision"], budget=2, opted_in=True)
        self.assertEqual(source.calls, [("incident", 1), ("incident", 1)])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["coverage"], {
            "history": "complete", "episode": "complete", "current": "unavailable"})

    def test_partial_provider_failure_withholds_all_delivery(self):
        source = Source()
        original_select = source.select

        def fail_second_route(query, budget):
            if query == "current":
                raise OSError("synthetic provider unavailable")
            return original_select(query, budget)

        source.select = fail_second_route
        result = coordinate(source, [
            {"name": "history", "query": "incident"},
            {"name": "current", "query": "current"},
        ], graph={"incident": {"id": "incident", "scope": "s", "revision": "r1",
                              "citation": "I-1", "children": []}},
            scope="s", revisions={"incident": "r1"},
            recheck=lambda item: item["revision"], budget=2, opted_in=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["evidence"], [])

    def test_confirmed_truncation_with_duplicate_identity_stops_without_spinning(self):
        source = Source()
        def repeated_selection(query, budget):
            source.calls.append((query, budget["max_ids"]))
            return {"refs": [{"id": "same", "revision": "r1"}], "truncation": "confirmed"}
        source.select = repeated_selection
        result = coordinate(source, [{"name": "history", "query": "incident"}],
            graph={"same": {"id": "same", "scope": "s", "revision": "r1",
                            "citation": "S-1", "children": []}},
            scope="s", revisions={"same": "r1"}, recheck=lambda item: item["revision"],
            budget=2, opted_in=True, now=lambda: len(source.calls) / 100)
        self.assertLessEqual(len(source.calls), 2)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["evidence"], [{"id": "same", "scope": "s", "revision": "r1",
                                               "citation": "S-1"}])

    def test_no_answer_route_does_not_cancel_a_supported_route(self):
        source = Source()
        source.revalidate = lambda selection: {
            "status": "ok" if selection["refs"] else "selection_unavailable"
        }
        result = coordinate(source, [
            {"name": "history", "query": "missing"},
            {"name": "current", "query": "present"},
        ], graph={"present": {"id": "present", "scope": "s", "revision": "r1",
                              "citation": "P-1", "children": []}},
            scope="s", revisions={"present": "r1"}, recheck=lambda item: item["revision"],
            budget=2, opted_in=True)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["coverage"], {"history": "unsupported", "current": "complete"})
        self.assertEqual([row["id"] for row in result["evidence"]], ["present"])

    def test_invalid_or_duplicate_route_names_are_rejected(self):
        with self.assertRaises(ValueError):
            coordinate(Source(), [{"name": "x", "query": "one"}, {"name": "x", "query": "two"}],
                graph={}, scope="s", revisions={}, recheck=lambda item: item["revision"], budget=2,
                opted_in=True)


class NativeOrchestrationIntegration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "store.db", "synthetic", "orchestration")
        records = {
            "incident": "Synthetic deployment incident failed.",
            "correction": "Synthetic deployment correction applied.",
            "recovery": "Synthetic deployment recovery succeeded.",
        }
        self.ids = {}
        for key, content in records.items():
            row = self.store.remember(content, "fixture")
            self.store.provenance_repair(row["id"], source_ref="synthetic-orchestration-test")
            self.ids[key] = row["id"]
        self.registry = CredentialRegistry(self.store)
        self.actor = self.registry.provision("fixture-agent", "test", "orchestration")
        self.native = Native(self.store, self.actor["token"])

    def test_real_native_selection_revalidation_and_multi_hop_citations(self):
        single_set = self.native.select("incident", {"max_ids": 1, "max_bytes": 4096})
        self.assertEqual(len(single_set["refs"]), 1)
        routes = [
            {"name": "incident", "query": "incident"},
            {"name": "correction", "query": "correction"},
            {"name": "recovery", "query": "recovery"},
        ]
        revisions = {}
        for route in routes:
            selected = self.native.select(route["query"], {"max_ids": 1, "max_bytes": 4096})
            self.assertEqual([ref["id"] for ref in selected["refs"]], [self.ids[route["name"]]])
            revisions[self.ids[route["name"]]] = selected["refs"][0]["revision"]
        incident, correction, recovery = (self.ids[key] for key in ("incident", "correction", "recovery"))
        graph = {
            incident: {"id": incident, "scope": "synthetic-scope", "revision": revisions[incident],
                       "citation": "synthetic://incident/1", "children": [correction]},
            correction: {"id": correction, "scope": "synthetic-scope", "revision": revisions[correction],
                         "citation": "synthetic://correction/1", "children": [recovery]},
            recovery: {"id": recovery, "scope": "synthetic-scope", "revision": revisions[recovery],
                       "citation": "synthetic://recovery/1", "children": []},
        }
        def recheck(row):
            _, current = self.native.snapshot([row["id"]])
            return current[0]["revision"] if current else None
        baseline = coordinate(self.native, [routes[0]], graph=graph, scope="synthetic-scope",
                              revisions=revisions, recheck=recheck, budget=3, opted_in=True)
        result = coordinate(self.native, routes, graph=graph, scope="synthetic-scope",
                            revisions=revisions, recheck=recheck, budget=3, opted_in=True)
        self.assertEqual(baseline["status"], "complete")
        self.assertEqual(len(baseline["evidence"]), 3)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["evidence"], baseline["evidence"])
        self.assertEqual([row["citation"] for row in result["evidence"]], [
            "synthetic://incident/1", "synthetic://correction/1", "synthetic://recovery/1"
        ])

    def test_real_native_stale_revision_is_withheld_after_correction(self):
        selected = self.native.select("incident", {"max_ids": 1, "max_bytes": 4096})
        old = selected["refs"][0]
        self.store.correct(old["id"], "Synthetic deployment incident repaired.", "fixture",
                           request_id="orchestration-correction")
        graph = {old["id"]: {"id": old["id"], "scope": "synthetic-scope",
                             "revision": old["revision"], "citation": "synthetic://incident/old",
                             "children": []}}
        result = coordinate(self.native, [{"name": "incident", "query": "incident"}],
            graph=graph, scope="synthetic-scope", revisions={old["id"]: old["revision"]},
            recheck=lambda row: row["revision"], budget=1, opted_in=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["evidence"], [])

    def test_real_native_no_answer_and_revoked_final_authorization(self):
        query = "quartzmoon-unmatched"
        single_set = self.native.select(query, {"max_ids": 1, "max_bytes": 4096})
        no_answer = coordinate(self.native, [{"name": "missing", "query": query}],
            graph={}, scope="synthetic-scope", revisions={}, recheck=lambda row: row["revision"],
            budget=1, opted_in=True)
        self.assertEqual(single_set["refs"], [])
        self.assertEqual(no_answer["status"], "unsupported")
        selected = self.native.select("incident", {"max_ids": 1, "max_bytes": 4096})
        ident = selected["refs"][0]["id"]
        revision = selected["refs"][0]["revision"]
        graph = {ident: {"id": ident, "scope": "synthetic-scope", "revision": revision,
                         "citation": "synthetic://incident/1", "children": []}}
        admin = self.registry.provision("fixture-admin", "test", "orchestration", "admin")
        admin_actor = self.registry.authenticate(admin["token"])
        original_select = self.native.select
        def revoke_after_select(query, budget, principal=None, *, hook=False):
            response = original_select(query, budget, principal, hook=hook)
            self.registry.revoke(self.actor["credential_id"], actor=admin_actor)
            return response
        self.native.select = revoke_after_select
        denied = coordinate(self.native, [{"name": "incident", "query": "incident"}],
            graph=graph, scope="synthetic-scope", revisions={ident: revision},
            recheck=lambda row: row["revision"], budget=1, opted_in=True)
        self.assertEqual(denied["status"], "unavailable")
        self.assertEqual(denied["evidence"], [])


if __name__ == "__main__":
    unittest.main()
