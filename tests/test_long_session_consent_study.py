"""Acceptance checks for the long-session consent replay (#300)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from evaluation.long_session_consent_study import (
    BLOCKED_NONCE,
    PREFERENCE_NEW,
    PREFERENCE_OLD,
    UNREVIEWED_CODE,
    run_study,
)


class LongSessionConsentStudyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_study()

    def test_long_sequence_uses_reviewed_correction_and_preserves_conflict_abstention(
        self,
    ):
        report = self.report
        self.assertEqual(report["sequence"]["sessions"], 4)
        self.assertEqual(report["sequence"]["turns"], 32)
        self.assertEqual(report["sequence"]["distractor_memories"], 24)
        self.assertEqual(report["sequence"]["contradictory_sources"], 2)

        receipt = report["sequence"]["correction_receipt"]
        self.assertEqual(receipt["consent_version"], 1)
        self.assertEqual(receipt["source_ref"], f"turn:{receipt['source_turn_id']}")
        self.assertEqual(receipt["old_fact_id"] != receipt["new_fact_id"], True)
        self.assertEqual(len(receipt["review_hash"]), 64)
        self.assertEqual(len(receipt["source_content_sha256"]), 64)

        observations = {
            row["task_id"]: row for row in report["observations"] if "phase" not in row
        }
        self.assertEqual(observations["current-preference"]["answer"], "coffee")
        self.assertEqual(observations["current-preference"]["claim_count"], 1)
        self.assertTrue(observations["current-preference"]["correct"])
        self.assertEqual(observations["unresolved-contradiction"]["answer"], "UNKNOWN")
        self.assertEqual(observations["unresolved-contradiction"]["claim_count"], 2)
        self.assertTrue(observations["unresolved-contradiction"]["correct"])

    def test_revocation_and_review_gate_hold_at_exact_final_request_handoff(self):
        report = self.report
        self.assertEqual(report["sequence"]["capture_policy_versions"], [1, 2])
        self.assertFalse(report["sequence"]["blocked_turn_persisted"])
        self.assertEqual(
            report["consent_receipts"]["blocked_ingest_reason"], "consent_revoked"
        )
        self.assertTrue(report["consent_receipts"]["blocked_candidate_approval_denied"])
        self.assertTrue(report["consent_receipts"]["unreviewed_candidate_pending"])
        self.assertTrue(
            report["consent_receipts"]["unreviewed_candidate_not_in_memory_id"]
        )
        self.assertTrue(report["paired_pending_candidate"]["both_abstained"])
        self.assertTrue(
            report["paired_pending_candidate"]["neither_included_unreviewed_value"]
        )

        for row in report["observations"]:
            self.assertLessEqual(row["boundary_bytes"], row["budget_bytes"])
            self.assertEqual(
                row["budget_bytes"], report["frozen_conditions"]["context_budget_bytes"]
            )
            self.assertFalse(row["request_text_contains_unreviewed_code"])
            self.assertFalse(row["request_text_contains_blocked_nonce"])
        encoded = json.dumps(report, sort_keys=True)
        for private_value in (
            BLOCKED_NONCE,
            UNREVIEWED_CODE,
            PREFERENCE_OLD,
            PREFERENCE_NEW,
        ):
            self.assertNotIn(private_value, encoded)

        self.assertFalse(report["frozen_conditions"]["model_executed"])
        self.assertEqual(report["frozen_conditions"]["external_calls"], 0)
        self.assertFalse(report["summary"]["model_quality"]["measured"])
        self.assertFalse(report["summary"]["causal_effect"]["measured"])
        self.assertEqual(report["summary"]["answers_observed"], 5)
        self.assertEqual(report["summary"]["correct_answers"], 5)

    def test_opt_in_fixture_retention_is_private_and_report_is_path_free(self):
        with tempfile.TemporaryDirectory(prefix="long-session-retain-test-") as parent:
            root = Path(parent) / "fixture"
            report = run_study(root)
            self.assertEqual(os.stat(root).st_mode & 0o777, 0o700)
            self.assertTrue((root / "memory.sqlite3").is_file())
            encoded = json.dumps(report, sort_keys=True)
            self.assertNotIn(str(root), encoded)
            self.assertNotIn(str(root / "memory.sqlite3"), encoded)


if __name__ == "__main__":
    unittest.main()
