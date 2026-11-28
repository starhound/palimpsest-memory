"""Issue 299: static test suggestions are scored against labeled Git changes."""

import json
import unittest

from evaluation.changed_code_test_impact import run_benchmark


class ChangedCodeTestImpactTests(unittest.TestCase):
    def test_positive_negative_and_unsupported_suggestion_sequences(self):
        report = run_benchmark()
        self.assertEqual(report["benchmark_version"], "changed-code-test-impact-v1")
        self.assertEqual(report["dataset_version"], "changed-code-test-impact-v1")
        self.assertEqual(report["summary"]["true_positives"], 1)
        self.assertEqual(report["summary"]["false_positives"], 1)
        self.assertEqual(report["summary"]["false_negatives"], 1)
        self.assertAlmostEqual(report["summary"]["precision"], 0.5)
        self.assertEqual(report["summary"]["recall"], 0.5)
        self.assertEqual(report["summary"]["unsupported_suggestions"], 1)
        self.assertFalse(report["summary"]["suggested_test_execution_observed"])
        self.assertFalse(report["summary"]["suggested_tests_were_run"])
        self.assertTrue(report["summary"]["fixture_tests_were_run"])
        self.assertFalse(report["summary"]["static_relevance_is_test_execution"])
        self.assertTrue(report["summary"]["fixture_test_execution_observed"])
        self.assertEqual(report["summary"]["fixture_test_executions"], 12)
        self.assertEqual(report["summary"]["fixture_test_suites_passed"], 3)
        denominators = report["summary"]["suggestion_denominators"]
        self.assertEqual(denominators["change_suggestion_path_instances"], 2)
        self.assertEqual(denominators["source_backed_suggestion_instances"], 1)
        self.assertEqual(denominators["unsupported_suggestion_instances"], 1)
        self.assertEqual(denominators["unique_suggested_paths_across_changes"], 2)
        self.assertTrue(
            report["summary"]["sparse_labels_are_not_human_relevance_truth"]
        )

        by_id = {sequence["id"]: sequence for sequence in report["sequences"]}
        self.assertEqual(
            by_id["math-logic-change-v1"]["source_backed_suggestions"],
            ["tests/test_math_ops.py"],
        )
        self.assertEqual(
            by_id["parser-move-refactor-v1"]["source_backed_suggestions"],
            [],
        )
        self.assertEqual(
            by_id["parser-move-refactor-v1"]["false_negatives"],
            ["tests/test_parser.py"],
        )
        self.assertEqual(
            by_id["isolated-logic-change-v1"]["unsupported_suggestions"],
            ["tests/test_isolated.py"],
        )
        self.assertEqual(by_id["documentation-only-change-v1"]["suggested_tests"], [])
        self.assertTrue(all(row["revisions_match_git"] for row in by_id.values()))
        self.assertTrue(
            all(row["test_execution_observed"] is False for row in by_id.values())
        )
        self.assertTrue(
            all(row["observed_test_execution"]["test_cases"] for row in by_id.values())
        )
        self.assertEqual(
            by_id["parser-move-refactor-v1"]["observed_test_execution"]["tests_failed"],
            1,
        )
