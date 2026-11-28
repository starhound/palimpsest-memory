"""Deterministic SCC summaries over bounded static module imports."""

import unittest

from palimpsest.module_cycles import summarize_module_cycles


class ModuleCycleSummaryTests(unittest.TestCase):
    def edge(self, source, target):
        return {
            "source_path": f"{source}.py",
            "source_name": source,
            "target_path": f"{target}.py",
            "target_name": target,
        }

    def test_acyclic_graph_has_no_components(self):
        result = summarize_module_cycles([self.edge("a", "b"), self.edge("b", "c")])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["cycles"], [])
        self.assertTrue(result["cycle_count_exact"])
        self.assertFalse(result["claims_execution_cycles"])

    def test_mutual_imports_are_deterministic_and_static(self):
        edges = [self.edge("b", "a"), self.edge("a", "b")]
        first = summarize_module_cycles(edges)
        second = summarize_module_cycles(reversed(edges))
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "complete")
        self.assertEqual(first["observed_cycle_count"], 1)
        self.assertEqual(
            [member["file_path"] for member in first["cycles"][0]["members"]],
            ["a.py", "b.py"],
        )
        self.assertFalse(first["claims_execution_cycles"])

    def test_graph_cap_refuses_a_partial_cycle_claim(self):
        edges = [self.edge(f"m{index}", f"m{index + 1}") for index in range(2049)]
        result = summarize_module_cycles(edges)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["reason"], "edge_limit")
        self.assertEqual(result["cycles"], [])
        self.assertFalse(result["cycle_count_exact"])
        self.assertFalse(result["full_graph_claimed"])


if __name__ == "__main__":
    unittest.main()
