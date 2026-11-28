"""Cross-runtime benchmark provenance and semantic-first comparisons."""

import copy
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from benchmarks.bench_code_index_incremental import (
    build_report as build_code_index_report,
)
from evaluation.benchmark_provenance import (
    attach_provenance,
    behavior_probes,
    compare_benchmark_reports,
    fixture_hashes,
    runtime_provenance,
)
from evaluation.bsc_ablation import run as run_bsc_ablation
from evaluation.load import compare_baseline as compare_load_baseline
from evaluation.load import compare_legacy_baseline, run_load
from evaluation.matched_vector import run_matched


class BenchmarkProvenanceTests(unittest.TestCase):
    def report(self, *, platform_release=None):
        value = {
            "benchmark_id": "fixture-example-v1",
            "configuration": {"size": 3, "seed": 29},
            "semantic_outcomes": {"returned": ["cedar", "orion"], "safe": True},
            "performance_metrics": {"p95_ms": 4.0},
        }
        attach_provenance(
            value, {"fixture.json": '{"seed":29,"items":["cedar","orion"]}'}
        )
        if platform_release is not None:
            value["reproducibility"]["runtime"]["platform"]["release"] = (
                platform_release
            )
        return value

    def test_runtime_report_records_python_sqlite_grammar_platform_and_behavior(self):
        report = runtime_provenance()
        python = report["runtime"]["python"]
        sqlite = report["runtime"]["sqlite"]
        host = report["runtime"]["platform"]
        self.assertEqual(python["version"], __import__("platform").python_version())
        self.assertEqual(
            python["grammar_major_minor"],
            f"{python['version_info'][0]}.{python['version_info'][1]}",
        )
        self.assertEqual(sqlite["runtime_version"], sqlite3.sqlite_version)
        self.assertTrue(sqlite["compile_options"])
        self.assertTrue(host["system"])
        self.assertEqual(report["behavior_probes"]["explicit_ddl_rollback"], True)
        self.assertEqual(report["behavior_probes"]["implicit_dml_rollback"], True)
        self.assertTrue(
            report["behavior_probes"]["sqlite_timestamp_output"].startswith(
                "2024-02-29T12:34:56."
            )
        )

    def test_fixture_hashes_are_content_sensitive_and_order_independent(self):
        one = fixture_hashes({"b": b"second", "a": "first"})
        two = fixture_hashes({"a": "first", "b": b"second"})
        changed = fixture_hashes({"a": "first", "b": b"changed"})
        self.assertEqual(one, two)
        self.assertNotEqual(one, changed)

    def test_same_semantics_and_environment_allow_timing_comparison(self):
        baseline = self.report()
        candidate = copy.deepcopy(baseline)
        candidate["performance_metrics"]["p95_ms"] = 5.0
        comparison = compare_benchmark_reports(baseline, candidate)
        self.assertTrue(comparison["semantic"]["passed"])
        self.assertEqual(comparison["performance"]["status"], "comparable")
        self.assertEqual(comparison["performance"]["metrics"][0]["ratio"], 1.25)

    def test_semantic_mismatch_blocks_timing_even_on_same_runtime(self):
        baseline = self.report()
        candidate = copy.deepcopy(baseline)
        candidate["semantic_outcomes"]["returned"].reverse()
        candidate["performance_metrics"]["p95_ms"] = 1.0
        comparison = compare_benchmark_reports(baseline, candidate)
        self.assertFalse(comparison["semantic"]["passed"])
        self.assertEqual(
            comparison["performance"]["status"], "blocked_semantic_or_input_mismatch"
        )
        self.assertEqual(comparison["performance"]["metrics"], [])

    def test_fixture_change_blocks_timing_and_old_runtime_skips_performance(self):
        baseline = self.report()
        changed_fixture = copy.deepcopy(baseline)
        attach_provenance(
            changed_fixture, {"fixture.json": '{"seed":29,"items":["other"]}'}
        )
        fixture_result = compare_benchmark_reports(baseline, changed_fixture)
        self.assertFalse(fixture_result["semantic"]["inputs_equal"])
        self.assertEqual(fixture_result["performance"]["metrics"], [])

        old_runtime = copy.deepcopy(baseline)
        old_runtime["reproducibility"]["runtime"]["python"]["version_full"] = (
            "3.10.0 (legacy probe)"
        )
        old_runtime["semantic_outcomes"] = copy.deepcopy(baseline["semantic_outcomes"])
        cross_version = compare_benchmark_reports(old_runtime, baseline)
        self.assertTrue(cross_version["semantic"]["passed"])
        self.assertEqual(
            cross_version["performance"]["status"], "incomparable_environment"
        )
        self.assertEqual(cross_version["performance"]["metrics"], [])

    def test_timestamp_and_transaction_probes_are_observations_not_baseline_writes(
        self,
    ):
        before = behavior_probes()
        self.assertEqual(before["explicit_ddl_rollback"], True)
        self.assertEqual(before["implicit_dml_rollback"], True)
        self.assertEqual(before["implicit_dml_opened_transaction"], True)
        self.assertEqual(behavior_probes(), before)

    def test_load_benchmark_checks_semantics_before_version_gated_timing(self):
        baseline = run_load(sizes=(2,), requests=2, workers=1)
        self.assertIn("reproducibility", baseline)
        self.assertTrue(baseline["semantic_outcomes"])
        self.assertTrue(compare_load_baseline(baseline, baseline)["passed"])

        changed = copy.deepcopy(baseline)
        changed["semantic_outcomes"][0]["errors"] += 1
        semantic_mismatch = compare_load_baseline(changed, baseline)
        self.assertFalse(semantic_mismatch["semantic"]["passed"])
        self.assertEqual(
            semantic_mismatch["performance"]["status"],
            "blocked_semantic_or_input_mismatch",
        )

        other_runtime = copy.deepcopy(baseline)
        other_runtime["reproducibility"]["runtime"]["sqlite"]["runtime_version"] = (
            "3.99.0"
        )
        cross_version = compare_load_baseline(other_runtime, baseline)
        self.assertTrue(cross_version["semantic"]["passed"])
        self.assertEqual(
            cross_version["performance"]["status"], "incomparable_environment"
        )
        self.assertFalse(cross_version["passed"])

    def test_legacy_comparator_is_pinned_for_archive_replay_only(self):
        baseline = run_load(sizes=(2,), requests=2, workers=1)
        legacy_baseline = copy.deepcopy(baseline)
        candidate = copy.deepcopy(baseline)
        for field in (
            "reproducibility",
            "benchmark_id",
            "semantic_outcomes",
            "performance_metrics",
        ):
            legacy_baseline.pop(field)
            candidate.pop(field)
        archived = compare_legacy_baseline(candidate, legacy_baseline)
        self.assertTrue(archived["passed"])
        self.assertNotIn("semantic", archived)
        self.assertNotIn("performance", archived)
        self.assertTrue(all(row["p95_ratio"] == 1 for row in archived["rows"]))
        modern = compare_load_baseline(candidate, legacy_baseline)
        self.assertFalse(modern["passed"])
        self.assertEqual(
            modern["performance"]["status"], "blocked_semantic_or_input_mismatch"
        )
        self.assertEqual(modern["performance"]["metrics"], [])
        with self.assertRaisesRegex(ValueError, "pre-provenance"):
            compare_legacy_baseline(baseline, baseline)

    def test_matched_vector_report_includes_semantics_fixture_and_runtime(self):
        report = run_matched(candidate_limit=6, limit=3)
        self.assertEqual(report["benchmark_id"], "matched-vector-v1")
        self.assertEqual(len(report["semantic_outcomes"]), 6)
        self.assertIn(
            "matched_vector_corpus.json", report["reproducibility"]["fixture_sha256"]
        )
        self.assertIn("sqlite", report["reproducibility"]["runtime"])

    def test_code_index_report_includes_semantics_fixture_and_runtime(self):
        real_check_output = subprocess.check_output

        def check_output(command, *args, **kwargs):
            if command[:2] == ["git", "merge-base"]:
                return "fixture-base\n"
            return real_check_output(command, *args, **kwargs)

        with patch(
            "benchmarks.bench_code_index_incremental.subprocess.check_output",
            side_effect=check_output,
        ):
            report = build_code_index_report([2])
        self.assertTrue(report["semantic_outcomes"]["2"]["incremental_matches_full"])
        self.assertIn(
            "synthetic_fixture_manifest.json",
            report["reproducibility"]["fixture_sha256"],
        )
        self.assertIn(
            "grammar_major_minor", report["reproducibility"]["runtime"]["python"]
        )

    def test_bsc_report_includes_semantics_fixture_and_runtime(self):
        report = run_bsc_ablation()
        self.assertEqual(len(report["semantic_outcomes"]), report["query_count"])
        self.assertIn(
            "bsc_ablation_corpus.json", report["reproducibility"]["fixture_sha256"]
        )


if __name__ == "__main__":
    unittest.main()
