"""Executable paired direct-Store BSC evaluation; no production data."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path


class BscAblationTests(unittest.TestCase):
    def test_executable_compares_same_eligible_candidates_and_reports_losses(self):
        result = subprocess.run(
            [sys.executable, "scripts/benchmark_bsc_ablation.py"],
            cwd=Path(__file__).resolve().parents[1],
            env=dict(os.environ, PYTHONPATH="."),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["route"], "palimpsest.store.Store.search_hybrid")
        self.assertEqual(report["version"], "direct-store-bsc-ablation-v1")
        self.assertTrue(report["passed"])
        self.assertFalse(report["model_usefulness_measured"])
        self.assertFalse(report["semantic_gain_measured"])
        self.assertEqual(report["candidate_mismatches"], 0)
        self.assertEqual(report["safety_violations"], 0)
        self.assertEqual(len(report["cases"]), report["query_count"])
        self.assertGreater(report["query_count"], 4)
        self.assertEqual(
            sum(report["ranking_comparison"].values()), report["query_count"]
        )
        self.assertEqual(len(report["corpus_sha256"]), 64)
        self.assertTrue(report["scorer_executed"])
        self.assertTrue(report["safety_positive_controls"])
        for case in report["cases"]:
            self.assertEqual(
                case["baseline"]["candidate_ids"], case["native"]["candidate_ids"]
            )
            self.assertEqual(case["baseline"]["encoder_calls"], 0)
            if case["native"]["candidate_ids"]:
                self.assertGreater(case["native"]["encoder_calls"], 0)
                self.assertEqual(case["native"]["status"], "scored")
            self.assertGreaterEqual(case["baseline"]["elapsed_ms"], 0)
            self.assertGreaterEqual(case["native"]["elapsed_ms"], 0)

    def test_report_aggregates_actual_rankings_without_discarding_negatives(self):
        from evaluation.bsc_ablation import run

        report = run()
        self.assertEqual(report["negative_query_count"], 2)
        self.assertEqual(report["negative_returned"], 0)
        for arm in ("baseline", "native"):
            rows = [case[arm] for case in report["cases"]]
            self.assertAlmostEqual(
                report["ranking_quality"][arm]["mean_reciprocal_rank"],
                sum(row["reciprocal_rank"] for row in rows) / len(rows),
            )
            self.assertEqual(
                report["ranking_quality"][arm]["authored_irrelevant_returned"],
                sum(row["authored_irrelevant_returned"] for row in rows),
            )
        self.assertEqual(
            report["ranking_quality"]["population"],
            "all frozen queries, including abstentions",
        )

    def test_empty_native_cohort_cannot_certify_executed_bsc(self):
        from unittest.mock import patch

        from evaluation import bsc_ablation

        original = bsc_ablation.compare_case

        def empty(*args, **kwargs):
            case = original(*args, **kwargs)
            for arm in ("baseline", "native"):
                case[arm].update(
                    candidate_ids=[],
                    result_ids=[],
                    encoder_calls=0,
                    status="empty",
                    reciprocal_rank=0.0,
                    authored_irrelevant_returned=0,
                )
            return case

        with patch.object(bsc_ablation, "compare_case", side_effect=empty):
            report = bsc_ablation.run()
        self.assertFalse(report["scorer_executed"])
        self.assertFalse(report["passed"])

    def test_frozen_fixture_identity_and_ranking_are_reproducible(self):
        from evaluation.bsc_ablation import run

        first = run()
        self.assertEqual(
            first.get("fixture_identity_policy"),
            "uuid5:direct-store-bsc-ablation-v1:creation-order",
        )
        second = run()
        for a, b in zip(first["cases"], second["cases"], strict=True):
            for arm in ("baseline", "native"):
                self.assertEqual(a[arm]["result_ids"], b[arm]["result_ids"])
