import unittest

from palimpsest.domains.cognition.evidence_hierarchy import (
    Limits, assemble, traverse,
)


class EvidenceHierarchyTests(unittest.TestCase):
    def test_rejects_cross_root_child_cycle(self):
        graph = {
            "a": {"scope": "p", "revision": "ra", "citation": "a", "children": ["b"]},
            "b": {"scope": "p", "revision": "rb", "citation": "b", "children": ["a"]},
        }
        with self.assertRaisesRegex(ValueError, "cycle"):
            traverse(graph, ["a", "b"], scope="p", revisions={"a": "ra", "b": "rb"})

    def test_missing_dependency_revision_is_rejected(self):
        graph = {
            "a": {"scope": "p", "revision": "ra", "citation": "a", "dependencies": ["b"], "children": []},
            "b": {"scope": "p", "revision": "rb", "citation": "b", "children": []},
        }
        with self.assertRaisesRegex(ValueError, "stale"):
            traverse(graph, ["a"], scope="p", revisions={})

    def test_traversal_cycle_scan_fails_closed_when_candidate_budget_is_exhausted(self):
        graph = {
            "a": {"scope": "p", "revision": "ra", "citation": "a", "children": ["b"]},
            "b": {"scope": "p", "revision": "rb", "citation": "b", "children": []},
        }
        with self.assertRaisesRegex(ValueError, "candidate limit"):
            traverse(graph, ["a"], scope="p", limits=Limits(candidates=1))

    def test_shared_dependency_dag_is_accepted(self):
        graph = {
            "a": {"scope": "p", "revision": "ra", "citation": "a", "children": ["c"]},
            "b": {"scope": "p", "revision": "rb", "citation": "b", "children": ["c"]},
            "c": {"scope": "p", "revision": "rc", "citation": "c", "children": []},
        }
        result = traverse(graph, ["a", "b"], scope="p")
        self.assertEqual(result["candidates"], 3)
        self.assertFalse(result["partial"])

    def test_multiple_selected_roots_do_not_turn_revisited_children_into_partial(self):
        graph = {
            "a": {"id": "a", "scope": "p", "revision": "ra", "citation": "a", "children": ["b"]},
            "b": {"id": "b", "scope": "p", "revision": "rb", "citation": "b", "children": ["c"]},
            "c": {"id": "c", "scope": "p", "revision": "rc", "citation": "c", "children": []},
        }
        result = traverse(graph, ["a", "b", "c"], scope="p", limits=Limits(candidates=3),
                          revisions={"a": "ra", "b": "rb", "c": "rc"})
        self.assertEqual([item["id"] for item in result["evidence"]], ["a", "b", "c"])
        self.assertFalse(result["partial"])

    def test_assembly_requires_affirmative_source_recheck(self):
        item = {"id": "one", "scope": "p", "revision": "r1", "citation": "c1"}
        with self.assertRaises((ValueError, TypeError)):
            assemble({"one": [item]}, scope="p", recheck=lambda _: None)

    def test_traverse_is_bounded_deduplicates_citations_and_marks_partial(self):
        graph = {
            "a": {"scope": "project", "revision": "ra", "citation": "c1", "children": ["b", "c"]},
            "b": {"scope": "project", "revision": "rb", "citation": "c2", "children": ["d"]},
            "c": {"scope": "project", "revision": "rc", "citation": "c1", "children": []},
            "d": {"scope": "project", "revision": "rd", "citation": "c3", "children": []},
        }
        result = traverse(graph, ["a"], scope="project", limits=Limits(depth=1, fanout=2, bytes=2048, candidates=4, timeout_ms=1000), now=lambda: 0)
        self.assertEqual([item["citation"] for item in result["evidence"]], ["c1", "c2", "c1"])
        self.assertTrue(result["partial"])

    def test_rejects_cycles_stale_dependencies_and_cross_scope(self):
        cycle = {"a": {"scope": "p", "citation": "1", "children": ["b"]}, "b": {"scope": "p", "citation": "2", "children": ["a"]}}
        with self.assertRaises(ValueError):
            traverse(cycle, ["a"], scope="p", limits=Limits(), now=lambda: 0)
        stale = {"a": {"scope": "p", "citation": "1", "children": ["b"], "dependencies": ["b"]}, "b": {"scope": "p", "citation": "2", "children": [], "revision": "old"}}
        with self.assertRaises(ValueError):
            traverse(stale, ["a"], scope="p", limits=Limits(), now=lambda: 0, revisions={"b": "new"})
        foreign = {"a": {"scope": "q", "citation": "1", "children": []}}
        with self.assertRaises(PermissionError):
            traverse(foreign, ["a"], scope="p", limits=Limits(), now=lambda: 0)

    def test_multi_hop_exposes_chain_over_single_set_baseline_and_no_answer_stays_empty(self):
        graph = {
            "decision": {"scope": "p", "revision": "rd", "citation": "decision", "children": ["prior"]},
            "prior": {"scope": "p", "revision": "rp", "citation": "prior", "children": []},
        }
        baseline = {"decision": graph["decision"]["citation"]}
        combined = traverse(graph, ["decision"], scope="p")
        self.assertEqual(len(baseline), 1)
        self.assertEqual([item["citation"] for item in combined["evidence"]], ["decision", "prior"])
        no_answer = traverse({}, [], scope="p")
        self.assertEqual(no_answer["evidence"], [])
        self.assertFalse(no_answer["partial"])

    def test_assembly_rechecks_and_emits_every_transitive_summary_dependency(self):
        dependency = {"id": "source", "scope": "p", "revision": "r1", "citation": "source citation"}
        summary = {"id": "summary", "scope": "p", "revision": "r2", "citation": "summary citation",
                   "dependencies": [dependency]}
        checked = []
        result = assemble({"combined": [summary]}, scope="p",
                          recheck=lambda item: checked.append(item["id"]) or item["revision"])
        self.assertCountEqual(checked, ["source", "summary"])
        self.assertEqual({row["id"] for row in result["evidence"]}, {"source", "summary"})

    def test_assembly_withholds_summary_when_transitive_dependency_is_stale(self):
        dependency = {"id": "source", "scope": "p", "revision": "r1", "citation": "source citation"}
        summary = {"id": "summary", "scope": "p", "revision": "r2", "citation": "summary citation",
                   "dependencies": [dependency]}
        with self.assertRaisesRegex(ValueError, "stale or unchecked"):
            assemble({"combined": [summary]}, scope="p",
                     recheck=lambda item: "changed" if item["id"] == "source" else item["revision"])
    def test_assembly_rechecks_each_set_and_does_not_claim_atomicity(self):
        sets = {"one": [{"id": "one", "scope": "p", "citation": "c1", "revision": "r1"}], "two": [{"id": "one", "scope": "p", "citation": "c1", "revision": "r1"}, {"id": "two", "scope": "p", "citation": "c2", "revision": "r2"}]}
        result = assemble(sets, scope="p", recheck=lambda item: item["revision"])
        self.assertEqual([row["citation"] for row in result["evidence"]], ["c1", "c2"])
        self.assertFalse(result["atomic"])
        self.assertEqual(result["coverage"], {"one": "complete", "two": "complete"})


if __name__ == "__main__":
    unittest.main()
