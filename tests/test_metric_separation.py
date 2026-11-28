"""Focused #44 regressions; synthetic observations test semantics, not benefit."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.metric_separation import (
    AXES, build_report, dashboard_rows, from_contract_report,
    from_usefulness_report, render_release,
)


def measurement(value, kind, source="fixture rubric"):
    return {"value": value, "kind": kind, "source": source}


class MetricSeparationTests(unittest.TestCase):
    def test_three_axes_are_independent_even_when_retrieval_succeeds(self):
        report = build_report([{
            "case_id": "one", "arm": "memory",
            "retrieval_quality": measurement(True, "relevance_rubric"),
            "task_correctness": measurement(False, "answer_rubric"),
        }], study_source="synthetic regression")
        axes = report["arms"]["memory"]
        self.assertEqual(axes["retrieval_quality"]["value"], 1.0)
        self.assertEqual(axes["task_correctness"]["value"], 0.0)
        self.assertIsNone(axes["user_usefulness"]["value"])
        self.assertNotIn("passed", report)
        self.assertNotIn("success", report)

    def test_partial_missing_data_uses_observed_denominator_not_eligible(self):
        rows = [{"case_id": str(i), "arm": "memory"} for i in range(4)]
        rows[0]["task_correctness"] = measurement(True, "hidden_acceptance")
        rows[1]["task_correctness"] = measurement(False, "hidden_acceptance")
        rows[2]["task_correctness"] = measurement(None, "hidden_acceptance")
        metric = build_report(rows, study_source="fixture")["arms"]["memory"]["task_correctness"]
        self.assertEqual((metric["numerator"], metric["denominator"], metric["eligible_count"],
                          metric["missing_count"], metric["status"], metric["value"]),
                         (1, 2, 4, 2, "partial", 0.5))
        self.assertEqual(metric["sources"], [{"kind": "hidden_acceptance", "source": "fixture rubric",
                                             "observed_count": 2, "missing_count": 1}])
        self.assertTrue(metric["numerator_definition"])
        self.assertTrue(metric["denominator_definition"])

    def test_all_unknown_is_not_zero_and_empty_study_has_no_success(self):
        report = build_report([{"case_id": "one", "arm": "memory"}], study_source="fixture")
        for metric in report["arms"]["memory"].values():
            self.assertEqual(metric["status"], "unknown")
            self.assertIsNone(metric["numerator"])
            self.assertEqual(metric["denominator"], 0)
            self.assertIsNone(metric["value"])
        empty = build_report([], study_source="empty fixture")
        self.assertEqual(empty["arms"], {})
        self.assertEqual(empty["status"], "unknown")
        self.assertIn("unknown", render_release(empty))

    def test_explicit_negative_feedback_is_measured_not_missing(self):
        report = build_report([{"case_id": "one", "arm": "memory",
                                "user_usefulness": measurement(False, "explicit_user_feedback",
                                                                "consented feedback export:event-1")}],
                              study_source="fixture")
        metric = report["arms"]["memory"]["user_usefulness"]
        self.assertEqual((metric["numerator"], metric["denominator"], metric["value"], metric["status"]),
                         (0, 1, 0.0, "measured"))

    def test_proxy_or_inferred_usefulness_is_rejected(self):
        for kind in ("retrieval", "answer_rubric", "rehearsal", "explicit_user_feedback "):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                build_report([{"case_id": "one", "arm": "memory",
                               "user_usefulness": measurement(True, kind)}], study_source="fixture")

    def test_rejects_truthy_values_missing_sources_duplicates_and_unknown_fields(self):
        good = {"case_id": "one", "arm": "memory",
                "task_correctness": measurement(True, "answer_rubric")}
        variants = []
        for value in (1, 0, "true", [], {}):
            row = copy.deepcopy(good); row["task_correctness"]["value"] = value; variants.append(row)
        for source in ("", " ", None):
            row = copy.deepcopy(good); row["task_correctness"]["source"] = source; variants.append(row)
        row = copy.deepcopy(good); row["success"] = True; variants.append(row)
        row = copy.deepcopy(good); row["task_correctness"]["passed"] = True; variants.append(row)
        for row in variants:
            with self.subTest(row=row), self.assertRaises(ValueError):
                build_report([row], study_source="fixture")
        with self.assertRaises(ValueError):
            build_report([good, good], study_source="fixture")
        with self.assertRaises(ValueError):
            build_report([good], study_source="")

    def test_arms_never_pool_and_output_is_order_invariant(self):
        rows = [{"case_id": "one", "arm": "baseline", "task_correctness": measurement(False, "answer_rubric")},
                {"case_id": "one", "arm": "memory", "task_correctness": measurement(True, "answer_rubric")}]
        report = build_report(rows, study_source="fixture")
        self.assertEqual(report, build_report(list(reversed(rows)), study_source="fixture"))
        self.assertEqual(report["arms"]["baseline"]["task_correctness"]["value"], 0.0)
        self.assertEqual(report["arms"]["memory"]["task_correctness"]["value"], 1.0)

    def test_legacy_extractive_adapter_does_not_promote_pass_or_feedback(self):
        raw = {"commit": "fixture", "passed": True, "rows": [
            {"case_id": "one", "memory_enabled": True, "relevant": True, "correct": False,
             "usefulness": True, "answer": "private answer must not be copied"},
            {"case_id": "two", "memory_enabled": True, "relevant": None},
            {"case_id": "one", "memory_enabled": False, "correct": True}]}
        report = from_usefulness_report(raw, source="fixture.json")
        self.assertEqual(report["arms"]["memory"]["task_correctness"]["value"], 0.0)
        self.assertEqual(report["arms"]["memory"]["user_usefulness"]["status"], "unknown")
        self.assertEqual(report["arms"]["baseline"]["retrieval_quality"]["status"], "unknown")
        self.assertNotIn("private answer", json.dumps(report))
        self.assertIn("extractive", json.dumps(report))
        with self.assertRaises(ValueError):
            from_usefulness_report({"rows": [{"case_id": "one", "memory_enabled": 1}]}, source="fixture")

    def test_contract_adapter_only_counts_actual_retrieval_contracts(self):
        report = from_contract_report({"passed": True, "checks": [
            {"name": "lexical_recall", "passed": True},
            {"name": "privacy_isolation", "passed": False},
            {"name": "abstention", "passed": None},
            {"name": "code_evidence_grounding", "passed": True},
            {"name": "temporal_normalization", "passed": True}]}, source="fixture contracts")
        axes = report["arms"]["contracts"]
        self.assertEqual((axes["retrieval_quality"]["numerator"], axes["retrieval_quality"]["denominator"]), (1, 2))
        self.assertEqual(axes["task_correctness"]["status"], "unknown")
        self.assertEqual(axes["user_usefulness"]["status"], "unknown")

    def test_dashboard_and_release_keep_all_axes_counts_sources_and_unknown(self):
        report = build_report([{"case_id": "one", "arm": "memory",
                                "retrieval_quality": measurement(True, "contract_check", "safe | rubric\nnext")}],
                              study_source="fixture")
        dashboard = dashboard_rows(report)
        self.assertEqual([r["axis"] for r in dashboard], list(AXES))
        for row in dashboard:
            self.assertEqual(row["metric"], report["arms"][row["arm"]][row["axis"]])
        release = render_release(report)
        for axis in AXES:
            self.assertIn(axis, release)
        self.assertIn("unknown", release)
        self.assertIn("1/1", release)
        self.assertIn("safe &#124; rubric next", release)
        self.assertNotIn("| safe | rubric", release)

    def test_cli_real_subprocess_all_formats_and_invalid_input(self):
        raw = {"schema_version": "metric-observations-v1", "study_source": "synthetic CLI fixture",
               "observations": [{"case_id": "one", "arm": "memory"}]}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.json"; path.write_text(json.dumps(raw))
            for fmt in ("json", "dashboard", "release"):
                result = subprocess.run([sys.executable, "-m", "palimpsest.metric_separation", "--input", str(path),
                                         "--format", fmt], text=True, capture_output=True, check=True)
                self.assertIn("unknown", result.stdout)
                if fmt != "release":
                    json.loads(result.stdout)
            path.write_text('{"schema_version":"metric-observations-v1","schema_version":"wrong"}')
            result = subprocess.run([sys.executable, "-m", "palimpsest.metric_separation", "--input", str(path)],
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)

    def test_cli_adapters_preserve_distinct_values_and_do_not_write_inputs(self):
        examples = {
            "extractive": {"passed": True, "rows": [{"case_id": "one", "memory_enabled": True,
                                                       "relevant": True, "correct": False}]},
            "contracts": {"passed": True, "checks": [{"name": "lexical_recall", "passed": True}]},
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "artifact.json"
            for input_format, raw in examples.items():
                original = json.dumps(raw); path.write_text(original)
                for fmt in ("json", "dashboard", "release"):
                    with self.subTest(input_format=input_format, fmt=fmt):
                        result = subprocess.run([sys.executable, "-m", "palimpsest.metric_separation",
                                                 "--input", str(path), "--input-format", input_format,
                                                 "--format", fmt], text=True, capture_output=True, check=True)
                        self.assertIn("user_usefulness", result.stdout)
                        self.assertIn("unknown", result.stdout)
                        if fmt == "json":
                            metrics = next(iter(json.loads(result.stdout)["arms"].values()))
                            self.assertEqual(metrics["retrieval_quality"]["value"], 1.0)
                            self.assertIsNone(metrics["user_usefulness"]["numerator"])
                            if input_format == "extractive":
                                self.assertEqual(metrics["task_correctness"]["value"], 0.0)
                        self.assertEqual(path.read_text(), original)
                self.assertEqual(list(Path(temporary).iterdir()), [path])

    def test_cli_rejects_missing_schema_nonfinite_and_nonboolean_without_output(self):
        invalid = ["{}", "[]", "NaN", '{"rows": []}',
                   '{"schema_version":"metric-observations-v1","study_source":"fixture","observations":'
                   '[{"case_id":"one","arm":"memory","task_correctness":'
                   '{"value":1,"kind":"answer_rubric","source":"fixture"}}]}']
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "invalid.json"
            for raw in invalid:
                with self.subTest(raw=raw):
                    path.write_text(raw)
                    result = subprocess.run([sys.executable, "-m", "palimpsest.metric_separation", "--input", str(path)],
                                            text=True, capture_output=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("Traceback", result.stderr)

    def test_existing_report_writer_adds_separation_to_json_and_markdown(self):
        from palimpsest.usefulness_evaluation import run_usefulness_evaluation
        with tempfile.TemporaryDirectory() as temporary, patch("palimpsest.usefulness_evaluation.REPORT_DIR", Path(temporary)):
            report = run_usefulness_evaluation("regression", write_reports=True)
            # Historical writer ends JSON with a literal backslash-n; preserve that legacy format here.
            text = (Path(temporary) / "hermes_usefulness.json").read_text()
            written = json.JSONDecoder().raw_decode(text)[0]
            self.assertEqual(written["metric_separation"], report["metric_separation"])
            self.assertEqual(written["metric_separation"]["arms"]["memory"]["user_usefulness"]["status"], "unknown")
            canonical = json.loads((Path(temporary) / "hermes_metric_separation.json").read_text())
            self.assertEqual(canonical, report["metric_separation"])
            self.assertEqual((Path(temporary) / "hermes_metric_separation.md").read_text(), render_release(canonical))
            md = (Path(temporary) / "hermes_usefulness.md").read_text()
            self.assertIn("user_usefulness", md)
            self.assertIn("unknown", md)


if __name__ == "__main__":
    unittest.main()
