"""Independent, synthetic acceptance protocol for retrieval v0.22."""

import unittest

from evaluation.retrieval_acceptance_v022 import (
    DEVELOPMENT_CASES,
    DEVELOPMENT_DATASET_SHA256,
    THRESHOLDS_SHA256,
    evaluate,
    validate_holdout_manifest,
)


class RetrievalAcceptanceV022Tests(unittest.TestCase):
    def test_synthetic_development_covers_required_classes(self):
        self.assertEqual(
            {case["class"] for case in DEVELOPMENT_CASES},
            {"exact_identifier", "paraphrase", "entity", "temporal", "multi_hop", "negative_missing", "negative_ineligible"},
        )

    def test_scoring_reports_each_class_backend_and_joint_acceptance(self):
        rows = []
        for case in DEVELOPMENT_CASES:
            rows.append({
                "case_id": case["id"], "backend": "synthetic-local",
                "returned_ids": list(case["expected_ids"]) if case["answerable"] else [],
                "latency_ms": 40, "stale_returns": 0, "unauthorized_returns": 0,
            })
        report = evaluate(DEVELOPMENT_CASES, rows)
        self.assertTrue(report["accepted"])
        self.assertGreaterEqual(report["overall"]["recall_at_5"], .85)
        self.assertIn("temporal", report["by_class"])
        self.assertIn("synthetic-local", report["by_backend"])
        self.assertEqual(report["overall"]["false_returns_on_negatives"], 0)
        self.assertEqual(report["overall"]["top1_accuracy"], 1.0)
        self.assertEqual(report["overall"]["abstention_precision"], 1.0)
        self.assertIn("abstention_precision", report["by_class"]["negative_missing"])

    def test_any_failed_gate_rejects_joint_acceptance(self):
        rows = [{"case_id": c["id"], "backend": "b", "returned_ids": list(c["expected_ids"][:1]), "latency_ms": 150, "stale_returns": 0, "unauthorized_returns": 0} for c in DEVELOPMENT_CASES]
        report = evaluate(DEVELOPMENT_CASES, rows)
        self.assertFalse(report["accepted"])
        self.assertFalse(report["gates"]["p95_under_150ms"])

    def test_ineligible_or_missing_candidate_on_negative_is_false_return(self):
        cases = [c for c in DEVELOPMENT_CASES if not c["answerable"]]
        rows = [{"case_id": c["id"], "backend": "b", "returned_ids": ["fixture-ineligible"], "latency_ms": 1, "stale_returns": 0, "unauthorized_returns": 0} for c in cases]
        report = evaluate(cases, rows)
        self.assertEqual(report["overall"]["false_returns_on_negatives"], 2)
        self.assertFalse(report["accepted"])

    def test_manifest_requires_all_sha256_identities_and_never_reads_content(self):
        good = {"schema_version": "retrieval-holdout-manifest-v1", "dataset_id": "independent-v1", "dataset_sha256": "a" * 64, "scorer_sha256": "b" * 64, "protocol_sha256": "c" * 64, "candidate_sha256": "d" * 64, "thresholds_sha256": THRESHOLDS_SHA256, "development_dataset_sha256": DEVELOPMENT_DATASET_SHA256}
        self.assertEqual(validate_holdout_manifest(good)["dataset_id"], "independent-v1")
        for key in ("dataset_sha256", "scorer_sha256", "protocol_sha256"):
            bad = good.copy()
            bad.pop(key)
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_holdout_manifest(bad)
        bad = good | {"dataset_sha256": "../not-a-hash"}
        with self.assertRaises(ValueError):
            validate_holdout_manifest(bad)

    def test_manifest_binds_frozen_thresholds_and_development_corpus(self):
        good = {"schema_version": "retrieval-holdout-manifest-v1", "dataset_id": "independent-v1", "dataset_sha256": "a" * 64, "scorer_sha256": "b" * 64, "protocol_sha256": "c" * 64, "candidate_sha256": "d" * 64, "thresholds_sha256": THRESHOLDS_SHA256, "development_dataset_sha256": DEVELOPMENT_DATASET_SHA256}
        for key in ("thresholds_sha256", "development_dataset_sha256"):
            bad = good | {key: "e" * 64}
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_holdout_manifest(bad)

    def test_multi_hop_requires_full_chain_in_top_five(self):
        case = next(case for case in DEVELOPMENT_CASES if case["class"] == "multi_hop")
        rows = [{"case_id": c["id"], "backend": "b",
                 "returned_ids": (["mem-copper"] if c["id"] == case["id"] else list(c["expected_ids"])),
                 "latency_ms": 1, "stale_returns": 0, "unauthorized_returns": 0}
                for c in DEVELOPMENT_CASES]
        self.assertEqual(evaluate(DEVELOPMENT_CASES, rows)["overall"]["recall_at_5"], .8)

    def test_class_metrics_use_only_rows_for_that_class(self):
        rows = []
        for case in DEVELOPMENT_CASES:
            rows.append({"case_id": case["id"], "backend": "b", "returned_ids": [],
                         "latency_ms": 110 if case["answerable"] else 1,
                         "stale_returns": int(case["answerable"]), "unauthorized_returns": 0})
        report = evaluate(DEVELOPMENT_CASES, rows)
        self.assertEqual(report["by_class"]["negative_missing"]["p95_latency_ms"], 1)
        self.assertEqual(report["by_class"]["negative_missing"]["stale_returns"], 0)
        for metrics in report["by_class"].values():
            with self.subTest(metric_class=metrics):
                self.assertTrue({
                    "case_count", "answerable_count", "recall_at_5", "top1_accuracy",
                    "false_returns_on_negatives", "abstention_count", "abstention_precision",
                    "p95_latency_ms", "stale_returns", "unauthorized_returns",
                }.issubset(metrics))
        self.assertEqual(report["by_class"]["exact_identifier"]["top1_accuracy"], 0.0)
        self.assertEqual(report["by_class"]["negative_missing"]["abstention_precision"], 1.0)

    def test_partial_cases_never_qualify_and_each_backend_needs_full_suite(self):
        cases = [DEVELOPMENT_CASES[0]]
        rows = [{"case_id": cases[0]["id"], "backend": "b", "returned_ids": ["mem-ada"],
                 "latency_ms": 1, "stale_returns": 0, "unauthorized_returns": 0}]
        self.assertFalse(evaluate(cases, rows)["accepted"])

    def test_duplicate_or_incomplete_run_rows_rejected(self):
        case = DEVELOPMENT_CASES[0]
        row = {"case_id": case["id"], "backend": "b", "returned_ids": [], "latency_ms": 3, "stale_returns": 0, "unauthorized_returns": 0}
        with self.assertRaises(ValueError):
            evaluate([case], [row, row])
        with self.assertRaises(ValueError):
            evaluate([case], [dict(row, latency_ms=-1)])


if __name__ == "__main__":
    unittest.main()
