import unittest

from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority

from palimpsest.domains.cognition.derived_knowledge import (
    DerivedKnowledge,
    DerivedKnowledgeConsumer,
)
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import SearchFixture


class DerivedKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.auth = OpenSearchAuthority(SearchFixture("derived-authority", index_uuid="derived-authority-index"), Embeddings(), "synthetic", "derived-test")
        self.auth.initialize()
        self.repo = OpenSearchAggregate(SearchFixture("derived-ledger", index_uuid="derived-ledger-index"), "synthetic", "derived-test")
        self.repo.initialize()
        self.ledger = DerivedKnowledge(self.auth, self.repo, max_scan=2)
        self.source = self.auth.remember("Orchid shelf is green.", "fixture", t_valid="2026-01-01T00:00:00Z")

    def test_summary_retains_exact_source_revision_and_withholds_after_correction(self):
        summary = self.ledger.synthesize("Orchid shelf color", [(self.source["id"], 1)], "Green.")
        self.assertEqual(summary["payload"]["kind"], "summary")
        self.assertEqual(summary["payload"]["dependencies"][0]["id"], self.source["id"])
        self.assertEqual(summary["payload"]["dependencies"][0]["revision"], 1)
        self.auth.correct(self.source["id"], "Orchid shelf is blue.", "fixture", 1,
                          t_valid="2026-02-01T00:00:00Z", actor="synthetic", request_id="correct-source")
        self.assertIsNone(self.ledger.read(summary["resource_id"]))
        receipt = self.ledger.reconcile([summary["resource_id"]])
        self.assertEqual(receipt["invalidated"], 1)
        self.assertEqual(self.ledger.read(summary["resource_id"]), None)

    def test_restart_reconciliation_finds_missed_expiry_and_is_bounded(self):
        a = self.auth.remember("Orchid shelf is green.", "fixture", t_valid="2026-01-01T00:00:00Z")
        b = self.auth.remember("Orchid tea is warm.", "fixture", t_valid="2026-01-01T00:00:00Z")
        first = self.ledger.synthesize("summary one", [(a["id"], 1)], "one")
        second = self.ledger.synthesize("summary two", [(b["id"], 1)], "two")
        self.auth.correct(a["id"], "Orchid shelf is blue.", "fixture", 1,
                          t_valid="2026-02-01T00:00:00Z", actor="synthetic", request_id="correct-a")
        restarted = DerivedKnowledge(self.auth, self.repo, max_scan=1)
        receipt = restarted.reconcile([first["resource_id"], second["resource_id"]])
        self.assertEqual(receipt["scanned"], 1)
        self.assertTrue(receipt["has_more"])
        receipt2 = restarted.reconcile([first["resource_id"], second["resource_id"]], after=receipt["next_after"])
        self.assertEqual(receipt2["scanned"], 1)
        self.assertIsNone(restarted.read(first["resource_id"]))
        self.assertIsNotNone(restarted.read(second["resource_id"]))

    def test_restart_reconciliation_enumerates_missed_events_from_ledger(self):
        a = self.auth.remember("Orchid shelf is green.", "fixture", t_valid="2026-01-01T00:00:00Z")
        b = self.auth.remember("Orchid tea is warm.", "fixture", t_valid="2026-01-01T00:00:00Z")
        c = self.auth.remember("Orchid vase is blue.", "fixture", t_valid="2026-01-01T00:00:00Z")
        first = self.ledger.synthesize("summary one", [(a["id"], 1)], "one")
        second = self.ledger.synthesize("summary two", [(b["id"], 1)], "two")
        third = self.ledger.synthesize("summary three", [(c["id"], 1)], "three")
        self.auth.correct(a["id"], "Orchid shelf is blue.", "fixture", 1,
                          t_valid="2026-02-01T00:00:00Z", actor="synthetic", request_id="missed-correct-a")
        receipt = self.ledger.reconcile_pending()
        self.assertEqual(receipt["enumerated"], 2)
        self.assertTrue(receipt["has_more"])
        next_receipt = self.ledger.reconcile_pending(after=receipt["next_after"])
        self.assertEqual(next_receipt["enumerated"], 1)
        self.assertFalse(next_receipt["has_more"])
        self.assertEqual(receipt["invalidated"] + next_receipt["invalidated"], 1)
        self.assertIsNone(self.ledger.read(first["resource_id"]))
        self.assertIsNotNone(self.ledger.read(second["resource_id"]))
        self.assertIsNotNone(self.ledger.read(third["resource_id"]))

    def test_opt_in_consumer_cache_hits_then_reauthorizes_and_evicts_on_correction(self):
        summary = self.ledger.synthesize("consumer summary", [(self.source["id"], 1)], "Green.")
        consumer = DerivedKnowledgeConsumer(self.ledger, enabled=True, max_entries=2)
        first = consumer.read(summary["resource_id"])
        second = consumer.read(summary["resource_id"])
        self.assertEqual(first, second)
        self.assertEqual(consumer.cache_hits, 1)
        self.auth.correct(self.source["id"], "Orchid shelf is blue.", "fixture", 1,
                          t_valid="2026-02-01T00:00:00Z", actor="synthetic", request_id="consumer-correction")
        self.assertIsNone(consumer.read(summary["resource_id"]))
        self.assertEqual(consumer.cache_size, 0)
        restarted = DerivedKnowledgeConsumer(DerivedKnowledge(self.auth, self.repo), enabled=True)
        self.assertIsNone(restarted.read(summary["resource_id"]))

    def test_revoked_revision_withdraws_projection_before_reconciliation(self):
        source_id = self.source["id"]
        ident = self.ledger.synthesize("summary", [(source_id, 1)], "Green.")["resource_id"]
        consumer = DerivedKnowledgeConsumer(self.ledger, enabled=True)
        self.assertIsNotNone(consumer.read(ident))
        self.auth.set_revision_retention(source_id, 1, "2026-02-01T00:00:00Z",
                                         "suppress", expected_revision=1)
        self.assertIsNone(consumer.read(ident))
        self.assertEqual(consumer.cache_size, 0)
        restarted = DerivedKnowledge(self.auth, self.repo, max_scan=1)
        self.assertIsNone(restarted.read(ident))
        self.assertEqual(restarted.reconcile_pending()["invalidated"], 1)
        self.assertEqual(restarted.reconcile_pending()["invalidated"], 0)

    def test_consumer_returns_detached_dependencies_on_miss_and_hit(self):
        ident = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")["resource_id"]
        consumer = DerivedKnowledgeConsumer(self.ledger, enabled=True)
        for _ in range(2):
            result = consumer.read(ident)
            self.assertEqual(result["dependencies"][0]["id"], self.source["id"])
            result["dependencies"][0]["id"] = "unrelated"
        self.assertEqual(consumer.read(ident)["dependencies"][0]["id"], self.source["id"])

    def test_consumer_reconciliation_does_not_prefetch_unscanned_rows(self):
        ids = [self.ledger.synthesize(str(i), [(self.source["id"], 1)], "Green.")["resource_id"]
               for i in range(3)]
        consumer = DerivedKnowledgeConsumer(self.ledger, enabled=True)
        self.assertEqual(consumer.reconcile(ids)["scanned"], 2)
        self.assertEqual(consumer.cache_size, 0)

    def test_consumer_reconciliation_evicts_expired_and_forgotten_sources(self):
        expired = self.auth.remember("Orchid lamp is amber.", "fixture", t_valid="2026-01-01T00:00:00Z")
        forgotten = self.auth.remember("Orchid bowl is white.", "fixture", t_valid="2026-01-01T00:00:00Z")
        expired_summary = self.ledger.synthesize("expired", [(expired["id"], 1)], "Amber.")
        forgotten_summary = self.ledger.synthesize("forgotten", [(forgotten["id"], 1)], "White.")
        consumer = DerivedKnowledgeConsumer(self.ledger, enabled=True)
        self.assertIsNotNone(consumer.read(expired_summary["resource_id"]))
        self.assertIsNotNone(consumer.read(forgotten_summary["resource_id"]))
        row = self.auth._read(expired["id"])
        self.auth._write(expired["id"], dict(row["_source"], expires_at="2020-01-01T00:00:00Z"), row)
        self.auth.forget(forgotten["id"], expected_revision=1,
                         request_id="consumer-forget-source", actor="synthetic")
        receipt = consumer.reconcile_pending()
        self.assertEqual(receipt["invalidated"], 2)
        self.assertEqual(consumer.cache_size, 0)
        self.assertIsNone(consumer.read(expired_summary["resource_id"]))
        self.assertIsNone(consumer.read(forgotten_summary["resource_id"]))

    def test_source_forget_withholds_derived_text_and_receipt_is_scoped(self):
        summary = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        self.auth.forget(self.source["id"], expected_revision=1, request_id="forget-source", actor="synthetic")
        self.assertIsNone(self.ledger.read(summary["resource_id"]))
        receipt = self.ledger.reconcile([summary["resource_id"]])
        self.assertEqual(receipt["invalidated"], 1)
        self.assertFalse(receipt["backup_erasure_claimed"])

    def test_adjudicated_candidate_promotes_to_exact_authority_dependency(self):
        from palimpsest.candidate_adjudication import (
            CandidateAdjudicator,
            PersonalPolicy,
        )
        from palimpsest.opensearch_candidates import OpenSearchCandidateService

        candidates = OpenSearchAggregate(SearchFixture("derived-candidates", index_uuid="derived-candidates-index"), "synthetic", "derived-test")
        candidates.initialize()
        service = OpenSearchCandidateService(candidates)
        adjudicator = CandidateAdjudicator(service, self.auth)
        captured = service.capture("synthetic-turn", "synthetic source", ["Quillbark panel is silver."],
                                   request_id="derived-capture", owner_actor="synthetic-owner")
        candidate_id = captured["candidates"][0]["id"]
        decision = adjudicator.adjudicate(candidate_id, PersonalPolicy(
            "synthetic-reviewer", "synthetic-owner", approve_unique=True, consolidate_duplicates=True))
        memory_id = decision["adjudication"]["payload"]["outcome"]["authority_memory_id"]
        memory = self.auth.inspect(memory_id)
        summary = self.ledger.synthesize("candidate-derived", [(memory_id, memory["revision"])], "Green.")
        self.assertEqual(summary["payload"]["dependencies"][0]["id"], memory_id)
        self.assertEqual(summary["payload"]["dependencies"][0]["revision"], memory["revision"])
        self.assertIsNotNone(self.ledger.read(summary["resource_id"]))

    def test_source_expiry_withholds_a_cached_summary(self):
        summary = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        doc = self.auth._read(self.source["id"])
        row = dict(doc["_source"], expires_at="2020-01-01T00:00:00Z")
        self.auth._write(self.source["id"], row, doc)
        self.assertIsNone(self.ledger.read(summary["resource_id"]))

    def test_restart_reconciliation_withholds_expired_and_forgotten_source_caches(self):
        expiring = self.auth.remember("Orchid lamp is amber.", "fixture", t_valid="2026-01-01T00:00:00Z")
        forgotten = self.auth.remember("Orchid bowl is white.", "fixture", t_valid="2026-01-01T00:00:00Z")
        expired_summary = self.ledger.synthesize(
            "expired source cache", [(expiring["id"], 1)], "Amber.")
        forgotten_summary = self.ledger.synthesize(
            "forgotten source cache", [(forgotten["id"], 1)], "White.")
        row = self.auth._read(expiring["id"])
        expired = dict(row["_source"], expires_at="2020-01-01T00:00:00Z")
        self.auth._write(expiring["id"], expired, row)
        self.auth.forget(forgotten["id"], expected_revision=1,
                         request_id="restart-forget-source", actor="synthetic")

        restarted = DerivedKnowledge(self.auth, self.repo, max_scan=2)
        receipt = restarted.reconcile_pending()

        self.assertEqual(receipt["invalidated"], 2)
        self.assertIsNone(restarted.read(expired_summary["resource_id"]))
        self.assertIsNone(restarted.read(forgotten_summary["resource_id"]))
        self.assertFalse(receipt["backup_erasure_claimed"])
        self.assertEqual(restarted.forget(forgotten_summary["resource_id"]), {
            "status": "withheld_from_ledger", "backup_erasure_claimed": False})

    def test_reviewed_fact_requires_configured_verifier_and_exact_evidence(self):
        with self.assertRaises(PermissionError):
            self.ledger.synthesize("reviewed", [(self.source["id"], 1)], "Green.", reviewed=True)

        checked = []
        allow = [True]
        def verify(evidence, dependencies):
            checked.append((evidence, dependencies))
            return allow[0] and evidence == {"id": "review-1", "revision": 7}

        reviewed = DerivedKnowledge(self.auth, self.repo, review_verifier=verify)
        fact = reviewed.synthesize("reviewed", [(self.source["id"], 1)], "Green.",
                                   reviewed=True, review_evidence={"id": "review-1", "revision": 7})
        self.assertEqual(fact["payload"]["kind"], "reviewed_fact")
        self.assertEqual(fact["payload"]["review_evidence"], {"id": "review-1", "revision": 7})
        self.assertIsNotNone(reviewed.read(fact["resource_id"]))
        self.assertEqual(len(checked), 2)
        self.assertEqual(checked[0][1][0]["id"], self.source["id"])
        allow[0] = False
        self.assertIsNone(reviewed.read(fact["resource_id"]))
        unverified = DerivedKnowledge(self.auth, self.repo)
        self.assertIsNone(unverified.read(fact["resource_id"]))
        receipt = unverified.reconcile([fact["resource_id"]])
        self.assertEqual(receipt["invalidated"], 0)
        self.assertNotIn("withheld", self.repo.get(fact["resource_id"])["payload"])

    def test_forget_receipt_does_not_claim_backup_erasure(self):
        summary = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        receipt = self.ledger.forget(summary["resource_id"])
        self.assertEqual(receipt["status"], "withheld_from_ledger")
        self.assertFalse(receipt["backup_erasure_claimed"])
        self.assertIsNone(self.ledger.read(summary["resource_id"]))

    def test_reviewed_fact_rejects_unrecognized_evidence(self):
        reviewed = DerivedKnowledge(self.auth, self.repo,
            review_verifier=lambda evidence, dependencies: evidence.get("id") == "approved-review")
        with self.assertRaises(PermissionError):
            reviewed.synthesize("reviewed", [(self.source["id"], 1)], "Green.",
                                reviewed=True, review_evidence={"id": "untrusted", "revision": 7})

    def test_read_rejects_empty_dependencies_and_changed_derived_text(self):
        empty = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        changed = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        self.repo.update(empty["resource_id"], expected_revision=1,
                         changes={"dependencies": []}, request_id="empty-dependencies")
        self.repo.update(changed["resource_id"], expected_revision=1,
                         changes={"text": "Unsupported text."}, request_id="changed-derived-text")
        self.assertIsNone(self.ledger.read(empty["resource_id"]))
        self.assertIsNone(self.ledger.read(changed["resource_id"]))

    def test_reconcile_is_idempotent_after_invalidation(self):
        summary = self.ledger.synthesize("summary", [(self.source["id"], 1)], "Green.")
        self.auth.correct(self.source["id"], "Orchid shelf is blue.", "fixture", 1,
                          t_valid="2026-02-01T00:00:00Z", actor="synthetic", request_id="idempotent-source")
        first = self.ledger.reconcile([summary["resource_id"]])
        state = self.repo.get(summary["resource_id"])
        second = self.ledger.reconcile([summary["resource_id"]])
        current = self.repo.get(summary["resource_id"])
        self.assertEqual(first["invalidated"], 1)
        self.assertEqual(second["invalidated"], 0)
        self.assertEqual(current["revision"], state["revision"])


if __name__ == "__main__":
    unittest.main()
