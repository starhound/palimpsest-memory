"""Focused contract measurements, not evidence of conversational benefit."""
import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from palimpsest import support_calibration as calibration
from palimpsest.store import Store


class CalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus, cls.raw = calibration.load_corpus(calibration.DEFAULT_CORPUS)
        cls.report = calibration.run_calibration()

    def test_actual_paths_report_independently(self):
        self.assertEqual(self.report["execution_status"], "measured")
        for name, profile in self.report["profiles"].items():
            self.assertEqual(set(profile["interfaces"]), set(calibration.INTERFACES))
            for interface, observed in profile["interfaces"].items():
                with self.subTest(profile=name, interface=interface):
                    self.assertEqual(observed["metrics"]["errors"], 0)
                    self.assertEqual(observed["metrics"]["queries"], len(self.corpus["queries"]))
                    self.assertEqual(observed["metrics"]["unsupported_retrieval"]["numerator"], 0)
                    self.assertEqual(observed["metrics"]["negative_false_positive_rate"]["value"], 0)
                    self.assertEqual(observed["metrics"]["negative_abstention"]["value"], 1)
                    for row in observed["observations"]:
                        self.assertEqual(row["abstained"], not row["returned_memory_ids"])
                        if interface.startswith("service.") and row["abstained"]:
                            self.assertEqual(row["retrieval_status"], "insufficient_evidence")
                            self.assertEqual(row["abstention_reason"], "no_eligible_evidence")

    def test_boundary_recall_tradeoff_is_measured_not_policy_change(self):
        expected = {"baseline": (5, 10), "direct-lower-boundary": (6, 9), "direct-higher-boundary": (4, 11)}
        for name, (recalled, abstained) in expected.items():
            for interface in self.report["profiles"][name]["interfaces"].values():
                self.assertEqual(interface["metrics"]["supported_recall"],
                                 {"numerator": recalled, "denominator": 7, "value": recalled / 7})
                self.assertEqual(interface["metrics"]["abstention"]["numerator"], abstained)
        self.assertFalse(self.report["policy"]["defaults_changed"])

    def test_relationships_aliases_and_eligibility_are_outside_override(self):
        for profile in self.report["profiles"].values():
            for interface in profile["interfaces"].values():
                rows = {r["id"]: r for r in interface["observations"]}
                self.assertEqual(rows["one-hop"]["returned_memory_ids"], ["atlas-owner", "mira-team"])
                self.assertEqual(rows["one-hop"]["effective_support_threshold"], 0.5)
                self.assertTrue(rows["alias"]["recalled"])
                for ident in ("private", "incomplete", "two-hop", "disconnected", "modifier", "predicate", "direct-negative"):
                    self.assertTrue(rows[ident]["abstained"])
                self.assertTrue(rows["paraphrase"]["abstained"])
                self.assertFalse(rows["paraphrase"]["recalled"])
                self.assertEqual(rows["one-hop"]["evidence"][1]["retrieval_path"], "entity-neighbor")

    def test_original_zero_fpr_gate_retains_full_corpus_and_controls(self):
        gate = self.report["negative_gate"]
        self.assertTrue(gate["passed"])
        self.assertEqual(gate["thresholds"]["max_false_positive_rate"], 0)
        self.assertEqual(gate["retrieval"]["support_threshold"], 0.5)
        for interface in gate["interfaces"].values():
            self.assertEqual(interface["negative_metrics"]["queries"], 36)
            self.assertEqual(interface["negative_metrics"]["false_positives"], 0)
            self.assertEqual(interface["control_metrics"]["recalled"], 8)

    def test_repeatable_actual_measurement_and_environment_restoration(self):
        before = dict(os.environ)
        second = calibration.run_calibration()
        self.assertEqual(second, self.report)
        self.assertEqual(dict(os.environ), before)
        self.assertIsNone(self.report["task_correctness"])
        self.assertIsNone(self.report["user_usefulness"])
        self.assertNotIn("benefit", self.report)

    def test_fault_empty_retrieval_cannot_masquerade_as_recall(self):
        with patch.object(Store, "search", return_value=[]):
            report = calibration.run_calibration()
        baseline = report["profiles"]["baseline"]["interfaces"]["store.search"]
        self.assertEqual(baseline["metrics"]["supported_recall"]["value"], 0)
        self.assertEqual(baseline["metrics"]["negative_false_positive_rate"]["value"], 0)
        self.assertFalse(report["negative_gate"]["passed"])

    def test_fault_exceptions_are_unknown_not_abstention(self):
        with patch.object(Store, "search", side_effect=RuntimeError("sensitive sentinel")):
            report = calibration.run_calibration()
        observed = report["profiles"]["baseline"]["interfaces"]["store.search"]
        self.assertEqual(report["execution_status"], "error")
        self.assertEqual(observed["metrics"]["errors"], 15)
        for key in ("supported_recall", "unsupported_retrieval", "abstention"):
            self.assertIsNone(observed["metrics"][key]["value"])
        self.assertNotIn("sensitive sentinel", json.dumps(report["profiles"]))
        self.assertTrue(all("abstained" not in r for r in observed["observations"]))

    def test_positive_extra_hit_counts_as_unsupported(self):
        rows = [{"expected_memory_ids": ["expected"], "recalled": True,
                 "unsupported_retrieval": True, "abstained": False}]
        metrics = calibration.summarize(rows)
        self.assertEqual(metrics["supported_recall"]["value"], 1)
        self.assertEqual(metrics["unsupported_retrieval"]["value"], 1)
        self.assertIsNone(metrics["negative_false_positive_rate"]["value"])

    def test_bad_corpora_rejected_before_store_creation(self):
        variants = []
        for key, value in (("provenance", "conversation"), ("queries", []), ("extra", True)):
            c = copy.deepcopy(self.corpus)
            c[key] = value
            variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["memories"][0]["support_score"] = True
        variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["profiles"][0]["overrides"] = c["profiles"][1]["overrides"]
        variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["profiles"][1]["overrides"] *= 2
        variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["profiles"][1]["overrides"][0]["result_type"] = "procedure"
        variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["queries"][0]["expected_memory_ids"] = ["missing"]
        variants.append(c)
        c = copy.deepcopy(self.corpus)
        c["queries"].append(c["queries"][0])
        variants.append(c)
        for corpus in variants:
            with self.subTest(corpus=variants.index(corpus)), self.assertRaises(ValueError):
                calibration.validate_corpus(corpus)

    def test_duplicate_json_nonfinite_oversize_and_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for data in (b'{"schema_version": 1, "schema_version": 2}', b'{"x": NaN}', b" " * 262145):
                path.write_bytes(data)
                with self.assertRaises(ValueError):
                    calibration.load_corpus(path)
            path.write_bytes(self.raw)
            link = Path(directory) / "link.json"
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                calibration.load_corpus(link)

    def test_no_network_or_non_temporary_store(self):
        original = Store.__init__
        paths = []
        def checked(store, db_path, *args, **kwargs):
            path = Path(db_path)
            self.assertIn("palimpsest-", path.parent.name)
            self.assertFalse(path.exists())
            paths.append(path)
            with self.assertRaises(RuntimeError):
                socket.create_connection(("127.0.0.1", 1))
            original(store, db_path, *args, **kwargs)
        with patch.object(Store, "__init__", checked):
            calibration.run_calibration()
        self.assertEqual(len(paths), 16)
        self.assertTrue(all(not p.parent.exists() for p in paths))

    def test_hashes_track_actual_fixture_and_runner(self):
        import hashlib
        self.assertEqual(self.report["corpus_sha256"], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(self.report["runner_sha256"], hashlib.sha256(Path(calibration.__file__).read_bytes()).hexdigest())
        self.assertRegex(self.report["commit"], r"^[0-9a-f]{40}$")
        self.assertIs(type(self.report["working_tree_dirty"]), bool)

    def test_search_observations_do_not_mutate_fixture_databases(self):
        observe = calibration._observe
        def checked(store, *args, **kwargs):
            with store._connection() as db:
                before = list(db.iterdump())
            row = observe(store, *args, **kwargs)
            with store._connection() as db:
                self.assertEqual(before, list(db.iterdump()))
            return row
        with patch.object(calibration, "_observe", checked):
            report = calibration.run_calibration()
        self.assertEqual(report["execution_status"], "measured")

    def test_setup_failure_cleans_temporary_databases_and_environment(self):
        paths = []
        original = Store.__init__
        def track(store, db_path, *args, **kwargs):
            paths.append(Path(db_path))
            original(store, db_path, *args, **kwargs)
        before = dict(os.environ)
        with patch.object(Store, "__init__", track), patch.object(Store, "remember", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                calibration.run_calibration()
        self.assertEqual(dict(os.environ), before)
        self.assertTrue(paths)
        self.assertTrue(all(not p.parent.exists() for p in paths))

    def test_cli_real_execution_and_invalid_input(self):
        import sys
        command = [sys.executable, "-m", "palimpsest.support_calibration"]
        actual = subprocess.run(command, cwd=calibration.ROOT, capture_output=True, text=True)
        self.assertEqual(actual.returncode, 0, actual.stderr)
        self.assertEqual(json.loads(actual.stdout), self.report)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text('{"provenance":"SECRET_SENTINEL"}')
            invalid = subprocess.run(command + ["--corpus", str(path)], capture_output=True, text=True)
        self.assertEqual(invalid.returncode, 2)
        self.assertNotIn("SECRET_SENTINEL", invalid.stdout + invalid.stderr)

    def test_cli_status_does_not_certify_calibration_or_benefit(self):
        report = copy.deepcopy(self.report)
        report["negative_gate"]["passed"] = False
        with patch.object(calibration, "run_calibration", return_value=report), patch("builtins.print"):
            self.assertEqual(calibration.main([]), 1)
        report["execution_status"] = "error"
        with patch.object(calibration, "run_calibration", return_value=report), patch("builtins.print"):
            self.assertEqual(calibration.main([]), 2)


if __name__ == "__main__":
    unittest.main()
