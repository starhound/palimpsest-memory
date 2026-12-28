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

    def test_metadata_revision_race_at_rejection_boundary_is_refused(self):
        self.capture("t1", "Orchid shelf is green.")
        (cid,) = self.capture("t2", "Orchid shelf is green.")
        original = self.service.reject

        def change_at_boundary(candidate_id, **kwargs):
            row = self.repo.get(candidate_id)
            self.repo.update(candidate_id, expected_revision=row["revision"],
                             changes={"review_note": "metadata-only change"},
                             request_id="synthetic-reject-metadata-race")
            return original(candidate_id, **kwargs)

        with patch.object(self.service, "reject", side_effect=change_at_boundary):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((result["status"], result["reason"]),
                         ("conflict", "candidate_changed_after_adjudication_review"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")

    def test_opposite_approval_at_rejection_boundary_wins_without_false_receipt(self):
        self.capture("t1", "Orchid shelf is green.")
        (cid,) = self.capture("t2", "Orchid shelf is green.")
        original = self.service.reject
        winner = {}

        def approve_at_boundary(candidate_id, **kwargs):
            row = self.service.inspect(candidate_id)
            winner["row"] = self.service.approve(
                candidate_id, row["confirmation_sha256"], actor="racer-approve",
                request_id="race-approve", expected_revision=row["revision"])
            return original(candidate_id, **kwargs)

        with patch.object(self.service, "reject", side_effect=approve_at_boundary):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertIn(result["status"], {"conflict", "held"})
        self.assertEqual(self.service.inspect(cid)["decision"], "approved")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])
        self.assertNotEqual(result.get("adjudication", {}).get("payload", {}).get("outcome", {}).get("decision"),
                            "rejected_duplicate")

    def test_interrupted_rejection_replays_exact_decision(self):
        self.capture("t1", "Orchid shelf is green.")
        (cid,) = self.capture("t2", "Orchid shelf is green.")
        original = self.repo.update

        def interrupt_receipt(resource_id, **kwargs):
            if resource_id == self.adjudicator._adjudication_id(cid):
                raise RuntimeError("synthetic interrupted rejection receipt")
            return original(resource_id, **kwargs)

        with patch.object(self.repo, "update", side_effect=interrupt_receipt):
            with self.assertRaisesRegex(RuntimeError, "interrupted rejection"):
                self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(self.service.inspect(cid)["decision"], "rejected")
        replay = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(replay["status"], "adjudicated")
        self.assertEqual(replay["adjudication"]["payload"]["outcome"]["decision"],
                         "rejected_duplicate")

    def test_consent_revocation_at_approval_boundary_blocks_mutation(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        original = self.service.approve_authoritative

        def revoke_at_boundary(candidate_id, confirmed_sha, authority, **kwargs):
            self.service.capture_consent_set(
                actor=OWNER, state="revoked", denied_categories=[], retention="durable",
                existing_history="retain", source="synthetic-boundary-test", expected_version=0)
            return original(candidate_id, confirmed_sha, authority, **kwargs)

        with patch.object(self.service, "approve_authoritative", side_effect=revoke_at_boundary):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual(result["status"], "held")
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])

    def test_opposite_rejection_at_approval_boundary_wins_without_promotion(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        original = self.service.approve_authoritative

        def reject_at_boundary(candidate_id, confirmed_sha, authority, **kwargs):
            row = self.service.inspect(candidate_id)
            self.service.reject(candidate_id, actor="racer-reject", request_id="race-reject",
                                expected_revision=row["revision"])
            return original(candidate_id, confirmed_sha, authority, **kwargs)

        with patch.object(self.service, "approve_authoritative", side_effect=reject_at_boundary):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertIn(result["status"], {"conflict", "held"})
        decided = self.service.inspect(cid)
        self.assertEqual(decided["decision"], "rejected")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])
        self.assertNotEqual(result.get("adjudication", {}).get("payload", {}).get("outcome", {}).get("decision"),
                            "approved")
        replay = self.service.inspect(cid)
        self.assertEqual(replay["decision"], "rejected")

    def test_metadata_revision_race_at_approval_boundary_is_refused(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        original = self.service.approve_authoritative

        def change_at_boundary(candidate_id, confirmed_sha, authority, **kwargs):
            self.repo.update(candidate_id, expected_revision=1,
                             changes={"review_note": "metadata-only change"},
                             request_id="synthetic-metadata-race")
            return original(candidate_id, confirmed_sha, authority, **kwargs)

        with patch.object(self.service, "approve_authoritative", side_effect=change_at_boundary):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((result["status"], result["reason"]),
                         ("conflict", "candidate_changed_after_adjudication_review"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])

    def test_stale_candidate_revision_cannot_be_committed_by_adjudication(self):
        (cid,) = self.capture("t1", "Orchid shelf is green.")
        finish = self.adjudicator._finish

        def change_before_commit(candidate_id, record, policy):
            self.repo.update(candidate_id, expected_revision=1,
                             changes={"content": "Orchid shelf is blue.",
                                      "confirmation_sha256": "0" * 64},
                             request_id="synthetic-candidate-change")
            return finish(candidate_id, record, policy)

        with patch.object(self.adjudicator, "_finish", side_effect=change_before_commit):
            result = self.adjudicator.adjudicate(cid, self.full)
        self.assertEqual((result["status"], result["reason"]),
                         ("conflict", "candidate_changed_after_adjudication_review"))
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])

    def test_near_twin_is_not_collapsed_and_conflicting_versions_stay_held(self):
        first, near = self.capture("t1", "Orchid shelf is green.",
                                   "The Orchid shelf is green near the window.")
        near_report = self.adjudicator.evaluate(near)
        self.assertEqual(near_report["recommendation"], "unique")
        self.assertEqual(near_report["duplicates"], [])
        left, right = self.capture("t2", "I prefer Orchid tea.",
                                  "I do not prefer Orchid tea.")
        for candidate_id in (left, right):
            result = self.adjudicator.adjudicate(candidate_id, self.full)
            self.assertEqual(result["status"], "held")
            self.assertEqual(self.service.inspect(candidate_id)["status"], "pending")
        self.assertEqual(self.service.inspect(first)["status"], "pending")

    def test_exact_duplicate_keeps_both_source_lineages_in_review_receipt(self):
        first, = self.capture("t1", "Orchid shelf is green.")
        second, = self.capture("t2", "  Orchid   shelf is green. ")
        first_turn = self.service.aggregates.get(first)["payload"]["turn_id"]
        second_turn = self.service.aggregates.get(second)["payload"]["turn_id"]
        done = self.adjudicator.adjudicate(second, self.full)
        provenance = done["adjudication"]["payload"]["provenance"]
        self.assertEqual(provenance["turn_id"], second_turn)
        first_provenance = self.adjudicator.evaluate(first)["provenance"]
        self.assertEqual(first_provenance["turn_id"], first_turn)
        self.assertEqual(provenance["candidate_id"], second)
        self.assertNotEqual(first_turn, second_turn)
        self.assertEqual(self.service.inspect(first)["status"], "pending")
        self.assertEqual(self.service.inspect(second)["status"], "rejected")

    def test_duplicate_decision_preserves_historical_fact_correction_intervals(self):
        start, boundary = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"
        original = self.authority.remember("Orchid shelf is green.", "fixture", t_valid=start)
        (candidate_id,) = self.capture("correction-duplicate", "Orchid shelf is green.")
        decision = self.adjudicator.adjudicate(candidate_id, self.full)
        self.assertEqual(decision["adjudication"]["payload"]["outcome"],
                         {"decision": "rejected_duplicate", "duplicate_of": original["id"]})
        corrected = self.authority.correct(original["id"], "Orchid shelf is blue.", "fixture-correction",
                                           original["revision"], request_id="synthetic-correction", t_valid=boundary)
        before = self.authority.search("Orchid shelf", as_of=start)
        after = self.authority.search("Orchid shelf", as_of=boundary)
        self.assertEqual([(row["id"], row["content"]) for row in before],
                         [(original["id"], "Orchid shelf is green.")])
        self.assertEqual([(row["id"], row["content"]) for row in after],
                         [(corrected["id"], "Orchid shelf is blue.")])

    def test_duplicate_target_correction_before_commit_refuses_rejection(self):
        target = self.authority.remember("Orchid shelf is green.", "fixture", t_valid="2026-01-01T00:00:00Z")
        (candidate_id,) = self.capture("target-corrected", "Orchid shelf is green.")
        original_finish = self.adjudicator._finish

        def correct_target_before_commit(ident, record, policy):
            self.authority.correct(target["id"], "Orchid shelf is blue.", "fixture-correction",
                                   target["revision"], request_id="target-changed", t_valid="2026-02-01T00:00:00Z")
            return original_finish(ident, record, policy)

        with patch.object(self.adjudicator, "_finish", side_effect=correct_target_before_commit):
            result = self.adjudicator.adjudicate(candidate_id, self.full)
        self.assertEqual((result["status"], result["reason"]),
                         ("conflict", "duplicate_target_changed_after_review"))
        self.assertEqual(self.service.inspect(candidate_id)["status"], "pending")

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
