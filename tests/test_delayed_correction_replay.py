"""Acceptance checks for the bounded offline correction replay (#301)."""

from __future__ import annotations

import unittest

from evaluation.delayed_correction_replay import run_study


class DelayedCorrectionReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_study()

    def test_delayed_reviewed_correction_changes_current_and_keeps_history(self):
        report = self.report
        receipts = report["receipts"]
        self.assertTrue(receipts["checks"]["preview_left_old_revision_active"])
        self.assertTrue(receipts["checks"]["confirmed_from_exact_source_turn"])
        self.assertTrue(receipts["checks"]["review_hash_bound_to_confirmed_revision"])
        self.assertTrue(receipts["checks"]["reopen_preserved_correction_event"])
        self.assertTrue(receipts["checks"]["current_search_returns_corrected_revision"])
        self.assertTrue(
            receipts["checks"]["historical_search_returns_original_revision"]
        )
        self.assertEqual(receipts["source_ref"], f"turn:{receipts['source_turn_id']}")
        self.assertEqual(
            receipts["new_content_sha256"], report["fixture"]["new_content_sha256"]
        )
        self.assertEqual(report["fixture"]["delay_seconds"], 90 * 24 * 60 * 60)

        by_task = {row["task_id"]: row for row in report["observations"]}
        self.assertEqual(
            len(report["frozen_conditions"]["task_set"]),
            report["summary"]["planned"],
        )
        self.assertEqual(
            by_task["post-correction-historical"]["as_of"],
            report["frozen_conditions"]["task_set"][0]["as_of"],
        )
        self.assertEqual(by_task["pre-correction-current"]["answer"], "3")
        self.assertEqual(by_task["post-correction-current"]["answer"], "7")
        historic = by_task["post-correction-historical"]
        self.assertEqual(historic["answer"], "3")
        self.assertEqual(historic["claims"][0]["id"], receipts["old_fact_id"])
        self.assertEqual(
            by_task["post-correction-current"]["claims"][0]["id"],
            receipts["new_fact_id"],
        )

        matched = report["matched_current_task"]
        self.assertEqual(matched["pre-correction-snapshot_answer"], "3")
        self.assertEqual(matched["post-correction-retrieval_answer"], "7")
        self.assertEqual(matched["paired_outcome"], "win")

    def test_conflicting_authorized_sources_abstain_and_no_model_claim_is_made(self):
        report = self.report
        ambiguous = next(
            row
            for row in report["observations"]
            if row["task_id"] == "ambiguous-source-abstention"
        )
        self.assertEqual(ambiguous["answer"], "UNKNOWN")
        self.assertEqual(len(ambiguous["claims"]), 2)
        self.assertTrue(report["summary"]["abstained_on_ambiguous_source"])
        self.assertEqual(report["summary"]["planned"], 4)
        self.assertEqual(report["summary"]["completed"], 4)
        self.assertEqual(report["summary"]["correct"], 4)
        self.assertFalse(report["frozen_conditions"]["model"]["executed"])
        self.assertEqual(report["frozen_conditions"]["model"]["calls"], 0)
        self.assertFalse(report["summary"]["model_quality"]["measured"])
        self.assertFalse(report["summary"]["causal_effect"]["measured"])
        self.assertIn("One synthetic lineage", report["summary"]["uncertainty"])


if __name__ == "__main__":
    unittest.main()
