"""Issue 302: synthetic candidate review workload, not a quality evaluation."""

import unittest

from evaluation.candidate_review_burden import run_benchmark


class CandidateReviewBurdenTests(unittest.TestCase):
    def test_repeated_distinct_and_changed_membership_sequences(self):
        report = run_benchmark()
        self.assertEqual(
            report["dataset_version"], "candidate-review-burden-sequences-v1"
        )
        self.assertEqual(report["rules_version"], "candidate-duplicates-v1")
        self.assertEqual(report["promotions"], 0)
        self.assertTrue(report["candidate_review_decisions_are_explicit"])

        repeated = report["sequences"][0]
        self.assertEqual(repeated["reason"], "whitespace_exact_v1")
        self.assertEqual(repeated["group_id_changes"], 2)
        self.assertEqual(repeated["member_presentations"], 9)
        self.assertEqual(repeated["repeated_member_presentations"], 5)
        self.assertEqual(repeated["hypothetical_bulk_dismiss_clicks_saved"], 2)
        self.assertEqual(repeated["source_inspections_preserved"], 4)

        distinct = report["sequences"][1]
        self.assertEqual(distinct["groups"], 0)
        self.assertEqual(distinct["candidate_reviews"], 3)

        churn = report["sequences"][2]
        self.assertTrue(churn["group_identity_changed"])
        self.assertEqual(churn["new_candidate_status_after_prior_rejection"], "pending")
        self.assertEqual(churn["signature_keyed_hypothetical_erroneous_carryover"], 1)
        self.assertEqual(churn["current_per_candidate_erroneous_carryover"], 0)

        summary = report["summary"]
        self.assertEqual(summary["explicit_candidate_review_actions"], 11)
        self.assertEqual(summary["individual_candidate_inspections"], 16)
        self.assertEqual(summary["hypothetical_safe_bulk_dismiss_clicks_saved"], 2)
        self.assertEqual(summary["source_inspections_saved"], 0)
        self.assertEqual(
            summary["signature_keyed_hypothetical_erroneous_dismissal_carryover"], 1
        )
        self.assertEqual(
            summary["current_per_candidate_erroneous_dismissal_carryover"], 0
        )
        self.assertFalse(summary["factual_correctness_claim"])


if __name__ == "__main__":
    unittest.main()
