"""Offline acceptance checks for the matched context compression experiment."""

from __future__ import annotations

import hashlib
import json
import unittest

from evaluation.context_compression import ENCODINGS, FIXTURE_PATH, run_experiment


class ContextCompressionExperimentTests(unittest.TestCase):
    def test_references_round_trip_and_compare_same_authorized_evidence(self):
        report = run_experiment()
        fixture = json.loads(FIXTURE_PATH.read_text())

        self.assertEqual(report["schema_version"], "context-compression-report-v1")
        self.assertEqual(
            report["fixture_sha256"],
            hashlib.sha256(FIXTURE_PATH.read_bytes()).hexdigest(),
        )
        self.assertEqual(report["fixture_record_count"], len(fixture["records"]))
        self.assertEqual(report["authorized_evidence_count"], len(fixture["records"]))
        self.assertEqual(set(report["same_evidence_wire_bytes"]), set(ENCODINGS))

        baseline_bytes = report["same_evidence_wire_bytes"]["json-utf8-v1"]
        for encoding in ENCODINGS[1:]:
            self.assertLess(
                report["same_evidence_wire_bytes"][encoding], baseline_bytes
            )

        baseline_counts = []
        for encoding, rows in report["budget_comparison"].items():
            self.assertEqual(len(rows), len(fixture["budgets_bytes"]))
            counts = []
            for row, budget in zip(rows, fixture["budgets_bytes"], strict=True):
                counts.append(row["included_records"])
                self.assertEqual(row["budget_bytes"], budget)
                self.assertTrue(row["within_full_envelope_budget"])
                self.assertLessEqual(row["wire_bytes"], budget)
                self.assertTrue(row["round_trip_equal"])
                self.assertEqual(
                    row["included_records"] + row["omitted_records"],
                    row["considered_records"],
                )
                self.assertEqual(
                    len(row["references_preserved"]), row["included_records"]
                )
                for reference in row["references_preserved"]:
                    self.assertTrue(reference["equal_after_decode"])
                    self.assertEqual(reference["source"], fixture["source"])
                    self.assertEqual(reference["citation"]["fact_id"], reference["id"])
                    self.assertEqual(
                        reference["citation"]["revision_id"], reference["id"]
                    )
                    self.assertEqual(
                        reference["attribution"]["memory_id"], reference["id"]
                    )
            if encoding == "json-utf8-v1":
                baseline_counts = counts

        self.assertTrue(
            any(
                row["included_records"] > baseline
                for encoding, rows in report["budget_comparison"].items()
                if encoding != "json-utf8-v1"
                for row, baseline in zip(rows, baseline_counts, strict=True)
            )
        )

    def test_no_token_cost_or_task_quality_claim_is_implied(self):
        report = run_experiment()
        self.assertEqual(report["token_cost"]["measured"], False)
        self.assertIsNone(report["token_cost"]["value"])
        self.assertEqual(report["model_task_quality"]["measured"], False)
        self.assertIsNone(report["model_task_quality"]["value"])
        self.assertFalse(report["lossy_quality_claim"])


if __name__ == "__main__":
    unittest.main()
