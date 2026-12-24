import copy
import unittest
from unittest.mock import patch

from palimpsest.candidate_adjudication import CandidateAdjudicator, PersonalPolicy
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService

from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import SearchFixture

OWNER = "owner-one"


class AdjudicationBase(unittest.TestCase):
    protected = False

    def setUp(self):
        self.repo = OpenSearchAggregate(SearchFixture("adjudicate-candidates", index_uuid="candidate-index"), "synthetic", "adjudicate-test")
        self.repo.initialize()
        self.service = OpenSearchCandidateService(self.repo)
        self.authority = OpenSearchAuthority(SearchFixture("adjudicate-authority", index_uuid="authority-index"), Embeddings(), "synthetic", "adjudicate-test")
        self.authority.initialize()
        self.adjudicator = CandidateAdjudicator(self.service, self.authority,
                                                protected_review=self.protected)
        self.full = PersonalPolicy("operator-one", OWNER, approve_unique=True, consolidate_duplicates=True)

    def capture(self, turn, *facts, owner=OWNER):
        result = self.service.capture(turn, "source text for " + turn, list(facts), request_id="cap-" + turn,
                                      owner_actor=owner)
        return [c["id"] for c in result["candidates"]]


class Adjudication(AdjudicationBase):
    def test_evaluate_is_read_only_and_needs_no_policy(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        before = copy.deepcopy(self.repo.backend.documents)
        report = self.adjudicator.evaluate(cid)
        self.assertEqual(report["recommendation"], "unique")
        self.assertIs(report["similarity_used"], False)
        self.assertTrue(report["provenance"]["turn_verified"])
        self.assertEqual(report["provenance"]["owner_actor"], OWNER)
        self.assertEqual(before, self.repo.backend.documents)
        with self.assertRaises(PermissionError):
            self.adjudicator.adjudicate(cid, None)
        self.assertEqual(before, self.repo.backend.documents)

    def test_no_switch_means_no_action_even_with_policy(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        held = self.adjudicator.adjudicate(cid, PersonalPolicy("operator-one", OWNER))
        self.assertEqual((held["status"], held["reason"]), ("held", "no_authorized_action"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])

    def test_unique_approval_records_provenance_and_vector_at_commit(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        done = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(done["status"], "adjudicated")
        outcome = done["adjudication"]["payload"]["outcome"]
        self.assertEqual(outcome["decision"], "approved")
        vector = outcome["vector"]
        self.assertEqual((vector["model"], vector["dimension"], vector["computed_at_commit"]),
                         ("fixture-v1", 2, True))
        self.assertEqual(done["adjudication"]["payload"]["provenance"]["turn_id"], "t1")
        self.assertEqual(done["adjudication"]["payload"]["authorized_by"], "operator-one")
        hits = self.authority.search("Orchid shelf", 5)
        self.assertEqual([h["content"] for h in hits], ["Orchid shelf is green."])
        self.assertEqual(hits[0]["id"], outcome["authority_memory_id"])
        # Replay is a no-op that returns the same durable record.
        again = self.adjudicator.adjudicate(cid, self.full)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["adjudication"], done["adjudication"])
        self.assertEqual(len(self.authority.search("Orchid shelf", 5)), 1)

    def test_interrupted_approval_resumes_without_a_second_memory(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        with patch.object(self.adjudicator, "_vector_receipt", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(self.service.inspect(cid)["status"], "approved")
        done = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(done["adjudication"]["payload"]["outcome"]["decision"], "approved")
        self.assertEqual(len(self.authority.search("Orchid shelf", 5)), 1)

    def test_exact_duplicates_consolidate_only_when_authorized(self):
        first, = self.capture("t1", "Orchid shelf is green.")
        second, = self.capture("t2", "  Orchid   shelf is green. ")
        report = self.adjudicator.evaluate(second)
        self.assertEqual((report["recommendation"], report["duplicate_of"]), ("duplicate_of_candidate", first))
        self.assertEqual(self.adjudicator.evaluate(first)["recommendation"], "unique")
        no_consolidate = PersonalPolicy("operator-one", OWNER, approve_unique=True)
        held = self.adjudicator.adjudicate(second, no_consolidate)
        self.assertEqual(held["reason"], "no_authorized_action")
        self.assertEqual(self.service.inspect(second)["status"], "pending")
        done = self.adjudicator.adjudicate(second, self.full)
        self.assertEqual(done["adjudication"]["payload"]["outcome"],
                         {"decision": "rejected_duplicate", "duplicate_of": first})
        self.assertEqual(self.service.inspect(second)["status"], "rejected")
        self.assertEqual(self.service.inspect(first)["status"], "pending")

    def test_candidate_repeating_an_approved_memory_is_a_memory_duplicate(self):
        first, = self.capture("t1", "Orchid shelf is green.")
        memory = self.adjudicator.adjudicate(first, self.full)["adjudication"]["payload"]["outcome"]
        second, = self.capture("t2", "Orchid shelf is green.")
        report = self.adjudicator.evaluate(second)
        self.assertEqual(report["recommendation"], "duplicate_of_memory")
        self.assertEqual(report["duplicate_of"], memory["authority_memory_id"])

    def test_similarity_is_never_truth(self):
        a, b = self.capture("t1", "Orchid shelf is green.", "Orchid shelf is not green at all.")
        # Both embed to the same fixture vector, so a similarity rule would merge them.
        self.assertEqual(self.authority._vector("Orchid shelf is green."),
                         self.authority._vector("Orchid shelf is not green at all."))
        for cid in (a, b):
            report = self.adjudicator.evaluate(cid)
            self.assertEqual(report["recommendation"], "unique")
            self.assertEqual(report["duplicates"], [])

    def test_conflicts_are_held_never_resolved(self):
        a, b = self.capture("t1", "I prefer Orchid tea.", "I do not prefer Orchid tea.")
        for cid in (a, b):
            report = self.adjudicator.evaluate(cid)
            self.assertEqual(report["recommendation"], "conflict_hold")
            held = self.adjudicator.adjudicate(cid, self.full)
            self.assertEqual(held["status"], "held")
            self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid tea", 5), [])

    def test_other_owners_candidates_are_not_covered(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.", owner="someone-else")
        held = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((held["status"], held["reason"]), ("held", "owner_not_covered_by_policy"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")

    def test_revoked_capture_consent_blocks_commit(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        current = self.service.capture_consent_inspect(actor=OWNER)
        self.service.capture_consent_set(actor=OWNER, expected_version=current["version"], state="revoked",
                                         denied_categories=[], retention="durable",
                                         existing_history="retain", source="fixture")
        held = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((held["status"], held["reason"]), ("held", "consent_revoked"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")

    def test_tampered_turn_provenance_is_refused(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        turn_id = self.service.aggregates.get(cid)["payload"]["turn_aggregate_id"]
        self.repo.update(turn_id, expected_revision=1, changes={"candidate_digests": []}, request_id="tamper")
        self.assertEqual(self.adjudicator.evaluate(cid)["recommendation"], "provenance_invalid")
        self.assertEqual(self.adjudicator.adjudicate(cid, self.full)["status"], "held")


class ProtectedReviewIsLeftAlone(AdjudicationBase):
    protected = True

    def test_deployment_with_protected_review_never_adjudicates(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        self.assertEqual(self.adjudicator.evaluate(cid)["recommendation"], "protected_review")
        held = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((held["status"], held["reason"]), ("held", "no_authorized_action"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])


class ProtectedClaimBlocksPersonalPath(AdjudicationBase):
    def test_existing_protected_claim_wins_over_personal_policy(self):
        from palimpsest.opensearch_protected_review import _candidate_claim_id

        (cid,) = self.capture("t1", "Orchid shelf is green.")
        self.repo.create(_candidate_claim_id(cid), {"claim": "fixture"}, request_id="claim")
        self.assertEqual(self.adjudicator.evaluate(cid)["recommendation"], "protected_review")
        self.assertEqual(self.adjudicator.adjudicate(cid, self.full)["status"], "held")
        self.assertEqual(self.service.inspect(cid)["status"], "pending")


if __name__ == "__main__":
    unittest.main()
