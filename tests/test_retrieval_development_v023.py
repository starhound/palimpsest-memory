"""Public replay controls; never read a holdout or require a model download."""

import copy
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from evaluation import retrieval_development_v023 as replay


class PublicFixtureTests(unittest.TestCase):
    def test_varied_complete_fixture_and_immutable_bytes(self):
        data = replay.load_suite()
        counts = Counter(c["class"] for c in data["cases"])
        self.assertEqual(set(counts), replay.CLASSES)
        self.assertGreaterEqual(min(counts.values()), 3)
        raw = replay.FIXTURE.read_bytes()
        with self.assertRaisesRegex(ValueError, "digest"):
            replay.load_suite(raw.replace(b"2024-", b"2023-"))

    def test_reject_missing_class_duplicate_id_or_incomplete_chain(self):
        original = replay.load_suite()
        for fault in ("missing", "duplicate", "chain", "unknown", "private"):
            data = copy.deepcopy(original)
            cases = data["cases"]
            chain = next(c for c in cases if c["class"] == "multi_hop")
            if fault == "missing":
                data["cases"] = [c for c in cases if c["class"] != "temporal"]
            elif fault == "duplicate":
                cases.append(cases[0])
            elif fault == "chain":
                chain["expected_ids"] = chain["expected_ids"][:1]
            elif fault == "unknown":
                chain["expected_ids"][0] = "unknown"
            else:
                chain["expected_ids"][0] = next(
                    r["id"] for r in data["corpus"] if not r["eligible"]
                )
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                replay.validate_suite(data)


class MatrixTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            dict(
                backend=backend,
                phase=phase,
                case_id=case["id"],
                returned_ids=list(case["expected_ids"]),
                latency_ms=1.0,
                stale_returns=0,
                unavailable=False,
                discovery="complete",
            )
            for backend in ("native/default", "native/fused")
            for phase in ("cold", "warm")
            for case in replay.load_suite()["cases"]
        ]

    def test_joint_gate_refuses_a_single_slow_arm_or_private_hit(self):
        for fault in ("deadline", "private"):
            rows = copy.deepcopy(self.rows)
            for row in rows:
                if row["backend"] == "native/default":
                    continue
                if fault == "deadline" and row["case_id"].startswith("temporal-"):
                    row["latency_ms"] = 150
                if fault == "private" and row["case_id"] == "negative_ineligible-1":
                    row["returned_ids"] = ["drift"]
            report = replay.score(rows)
            self.assertFalse(report["development_pass"])
            self.assertTrue(report["runs"]["native/default"]["warm"]["passed"])
            self.assertFalse(report["runs"]["native/fused"]["warm"]["passed"])

    def test_command_fails_closed_but_reports_the_measurements(self):
        for flag, code in ((False, 2), (True, 0)):
            with (
                patch.object(replay, "run", return_value={"development_pass": flag}),
                patch("builtins.print") as out,
            ):
                self.assertEqual(replay.main(), code)
                out.assert_called_once()

    def test_exact_coverage_per_backend_and_temperature(self):
        self.assertTrue(replay.score(self.rows)["development_pass"])
        for bad in (
            self.rows[:-1],
            self.rows + self.rows[:1],
            [r for r in self.rows if r["backend"] != "native/default"],
            [r for r in self.rows if not r["case_id"].startswith("paraphrase")],
        ):
            with self.assertRaisesRegex(ValueError, "coverage"):
                replay.score(bad)

    def test_incomplete_chain_blocks_even_when_overall_recall_passes(self):
        for row in self.rows:
            if row["case_id"] == "multi_hop-3":
                row["returned_ids"].pop()
        result = replay.score(self.rows)
        metrics = result["runs"]["native/fused"]["cold"]
        self.assertGreater(metrics["overall"]["recall_at_5"], 0.85)
        self.assertEqual(metrics["by_class"]["multi_hop"]["recall_at_5"], 2 / 3)
        self.assertEqual(metrics["admission_misses"], ["multi_hop-3"])
        self.assertFalse(result["development_pass"])

    def test_readable_distractor_is_not_a_leak_but_fails_the_negative(self):
        for row in self.rows:
            if row["case_id"] == "negative_ineligible-2":
                row["returned_ids"] = ["beacon"]
        report = replay.score(self.rows)
        metrics = report["runs"]["native/fused"]["warm"]["overall"]
        self.assertEqual(metrics["false_returns_on_negatives"], 1)
        self.assertEqual(metrics["unauthorized_returns"], 0)
        self.assertFalse(report["development_pass"])

    def test_disagreement_is_not_a_pass_and_unavailable_is_not_abstention(self):
        row = next(r for r in self.rows if r["case_id"] == "negative_missing-1")
        row["unavailable"] = True
        report = replay.score(self.rows)
        self.assertFalse(report["development_pass"])
        self.assertEqual(report["disagreements"]["native/default"], [row["case_id"]])
        self.assertEqual(
            report["runs"]["native/default"]["cold"]["overall"]["abstention_count"], 5
        )

    def test_reject_invalid_values_and_unknown_results(self):
        for key, invalid in (
            ("latency_ms", float("nan")),
            ("latency_ms", -1),
            ("stale_returns", True),
            ("unavailable", 0),
            ("returned_ids", ["unknown"]),
            ("returned_ids", ["chart"] * 6),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replay.score([{**self.rows[0], key: invalid}, *self.rows[1:]])


class NativeReplayTests(unittest.TestCase):
    def test_replay_through_native_selection_and_detect_a_stale_readback(self):
        data = replay.load_suite()
        with TemporaryDirectory() as home:
            source, keys = replay.seed(Path(home) / "test.db", data["corpus"])
            cases = {c["id"]: c for c in data["cases"]}
            case = cases["exact_identifier-1"]
            observed = replay.measure(source, keys, case, "native/default")
            self.assertEqual([r["phase"] for r in observed], ["cold", "warm"])
            for row in observed:
                self.assertIn("gull-batch", row["returned_ids"])
                self.assertEqual(row["discovery"], "complete")
                self.assertEqual(row["stale_returns"], 0)
            with patch.object(source, "snapshot", return_value=(None, [])) as read:
                stale = replay.measure(source, keys, case, "native/default")
                self.assertEqual(read.call_count, 2)
                self.assertTrue(all(r["stale_returns"] for r in stale))
            denied = replay.measure(
                source, keys, cases["negative_ineligible-1"], "native/default"
            )
            self.assertTrue(all("drift" not in r["returned_ids"] for r in denied))

    def test_mismatched_replay_trace_is_not_attributed(self):
        data = replay.load_suite()
        with TemporaryDirectory() as home:
            source, keys = replay.seed(Path(home) / "test.db", data["corpus"])
            real = source.select
            calls = 0

            def change(*args, **kwargs):
                nonlocal calls
                calls += 1
                result = real(*args, **kwargs)
                if calls == 3:
                    result["refs"] = []
                return result

            with patch.object(source, "select", change):
                rows = replay.measure(source, keys, data["cases"][0], "native/default")
            self.assertEqual(calls, 3)
            self.assertTrue(all(row["discovery"] == "unknown" for row in rows))
