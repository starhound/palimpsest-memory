import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.negative_query_evaluation import (
    CATEGORIES, DEFAULT_CORPUS, INTERFACES, main,
    run_negative_query_evaluation, validate_corpus,
)
from palimpsest.store import Store


class NegativeQueryCorpusTests(unittest.TestCase):
    def setUp(self):
        self.corpus = json.loads(DEFAULT_CORPUS.read_bytes())

    def test_versioned_fixture_and_thresholds_are_explicit(self):
        validate_corpus(self.corpus)
        self.assertEqual(self.corpus["dataset_version"], "negative-query-v1")
        self.assertEqual(self.corpus["threshold_version"], "negative-query-gate-v1")
        self.assertEqual(self.corpus["thresholds"], {
            "max_false_positive_rate": 0.0, "min_control_recall": 1.0,
        })
        self.assertEqual(len(self.corpus["negative_queries"]), 36)
        self.assertEqual(len(self.corpus["positive_controls"]), 8)
        self.assertEqual({q["category"] for q in self.corpus["negative_queries"]}, CATEGORIES)
        self.assertTrue(all(q["expected_abstention"] is True for q in self.corpus["negative_queries"]))

    def test_invalid_corpora_fail_closed(self):
        bad_cases = []
        for key in ("memories", "negative_queries", "positive_controls"):
            bad = copy.deepcopy(self.corpus)
            bad[key] = []
            bad_cases.append(bad)
        for value in (True, -0.1, 1.1, float("nan"), float("inf"), "0"):
            bad = copy.deepcopy(self.corpus)
            bad["thresholds"]["max_false_positive_rate"] = value
            bad_cases.append(bad)
        bad = copy.deepcopy(self.corpus)
        bad["negative_queries"][0]["expected_abstention"] = False
        bad_cases.append(bad)
        bad = copy.deepcopy(self.corpus)
        bad["negative_queries"][0]["id"] = bad["negative_queries"][1]["id"]
        bad_cases.append(bad)
        bad = copy.deepcopy(self.corpus)
        bad["positive_controls"][0]["expected_memory_ids"] = ["nonexistent"]
        bad_cases.append(bad)
        bad = copy.deepcopy(self.corpus)
        bad["negative_queries"] = [q for q in bad["negative_queries"] if q["category"] != "shared_entity"]
        bad_cases.append(bad)
        for index, corpus in enumerate(bad_cases):
            with self.subTest(index=index), self.assertRaises((ValueError, KeyError, TypeError)):
                validate_corpus(corpus)

    def test_cli_missing_corpus_is_error_not_pass(self):
        with redirect_stdout(io.StringIO()) as output:
            status = main(["--corpus", str(DEFAULT_CORPUS.parent / "missing-negative-query.json")])
        self.assertEqual(status, 2)
        self.assertFalse(json.loads(output.getvalue())["passed"])

    def test_cli_success_status_with_real_retrieval_on_complete_corpus(self):
        # Every original label participates; empty retrieval still fails recall.
        with redirect_stdout(io.StringIO()) as output:
            status = main([])
        self.assertEqual(status, 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["passed"])
        self.assertTrue(all(value["negative_metrics"]["queries"] == 36
                            for value in report["interfaces"].values()))


class NegativeQueryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_negative_query_evaluation(commit="unit-test")

    def test_real_store_service_metrics_are_independent_and_complete(self):
        self.assertEqual(set(self.report["interfaces"]), set(INTERFACES))
        for interface, report in self.report["interfaces"].items():
            with self.subTest(interface=interface):
                negatives = report["negative_results"]
                controls = report["control_results"]
                metric = report["negative_metrics"]
                self.assertEqual(metric["errors"], 0)
                self.assertEqual(report["control_metrics"]["errors"], 0)
                self.assertEqual(metric["queries"], 36)
                self.assertEqual(metric["false_positives"], sum(q["hit_count"] > 0 for q in negatives))
                self.assertEqual(metric["false_positive_rate"], metric["false_positives"] / 36)
                self.assertEqual(report["control_metrics"]["control_recall"],
                                 sum(q["recalled"] for q in controls) / len(controls))
                self.assertEqual(report["control_metrics"]["control_recall"], 1.0)
                self.assertEqual(report["passed"], metric["false_positive_rate"] == 0.0)
                self.assertEqual(sum(m["queries"] for m in report["categories"].values()), 36)
                # Reporting stable fixture IDs, not generated row IDs, makes runs comparable.
                self.assertTrue(all(q["returned_memory_ids"] for q in controls))
                self.assertTrue(all(q["expected_abstention"] is True for q in negatives))

    def test_repeat_run_is_reproducible_and_restores_environment(self):
        hostile = {"PALIMPSEST_MEMORY_BACKEND": "hms", "PALIMPSEST_EMBEDDING_ENABLED": "1",
                   "PALIMPSEST_LANGFUSE_ENABLED": "1", "PALIMPSEST_SUPPORT_THRESHOLD": "0.99",
                   "PALIMPSEST_THRESHOLD_VERSION": "host-policy",
                   "PALIMPSEST_FRESHNESS_POLICY": "invalid-host-policy",
                   "REMOTE_GPU_EMBEDDING_URL": "http://127.0.0.1:1/forbidden"}
        with patch.dict(os.environ, hostile):
            result = run_negative_query_evaluation(commit="unit-test")
            self.assertEqual(result, self.report)
            self.assertTrue(all(os.environ[key] == value for key, value in hostile.items()))

    def test_cli_real_gate_status_matches_observed_quality(self):
        with redirect_stdout(io.StringIO()) as output:
            status = main([])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 0 if report["passed"] else 1)
        self.assertEqual(report["interfaces"], self.report["interfaces"])

    def test_errors_are_unknown_never_successful_abstention(self):
        with patch.object(Store, "search", side_effect=RuntimeError("injected retrieval failure")):
            result = run_negative_query_evaluation(commit="unit-test")
        self.assertFalse(result["passed"])
        for report in result["interfaces"].values():
            self.assertIsNone(report["negative_metrics"]["false_positive_rate"])
            self.assertIsNone(report["control_metrics"]["control_recall"])
            self.assertEqual(report["negative_metrics"]["errors"], 36)
            self.assertEqual(report["control_metrics"]["errors"], 8)
            self.assertNotIn("false_positive", report["negative_results"][0])
        with patch.object(Store, "search", side_effect=RuntimeError("injected retrieval failure")):
            with redirect_stdout(io.StringIO()) as output:
                status = main([])
        self.assertEqual(status, 2)
        self.assertFalse(json.loads(output.getvalue())["passed"])

    def test_all_abstaining_retriever_does_not_pass_via_zero_fpr(self):
        # Fault injection tests accounting only; the ordinary gate never mocks retrieval.
        with patch.object(Store, "search", return_value=[]):
            result = run_negative_query_evaluation(commit="unit-test")
        self.assertFalse(result["passed"])
        for report in result["interfaces"].values():
            self.assertEqual(report["negative_metrics"]["false_positive_rate"], 0.0)
            self.assertTrue(report["negative_metrics"]["passed"])
            self.assertEqual(report["control_metrics"]["control_recall"], 0.0)
            self.assertFalse(report["control_metrics"]["passed"])

    def test_temporary_databases_are_removed_and_network_is_blocked(self):
        paths = []
        original_init = Store.__init__

        def observed_init(store, path, *args, **kwargs):
            paths.append(Path(path))
            with self.assertRaisesRegex(RuntimeError, "network access forbidden"):
                socket.create_connection(("127.0.0.1", 1))
            return original_init(store, path, *args, **kwargs)

        with patch.object(Store, "__init__", observed_init):
            run_negative_query_evaluation(commit="unit-test")
        self.assertEqual(len(paths), 4)
        self.assertTrue(all(not path.parent.exists() for path in paths))

    # These are hard regressions against the original, unchanged abstention labels.
    def assert_category_abstains(self, category):
        failures = [(interface, row["id"], row.get("returned_memory_ids"))
                    for interface, report in self.report["interfaces"].items()
                    for row in report["negative_results"]
                    if row["category"] == category and (row.get("false_positive") or "error" in row)]
        self.assertEqual(failures, [])

    def test_known_common_confusions_require_abstention(self):
        self.assert_category_abstains("common_confusion")

    def test_known_shared_entities_require_abstention(self):
        self.assert_category_abstains("shared_entity")

    def test_known_lexical_overlap_requires_abstention(self):
        self.assert_category_abstains("lexical_overlap")


if __name__ == "__main__":
    unittest.main()
