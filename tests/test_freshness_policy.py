import tempfile
import unittest
from pathlib import Path

from palimpsest.store import Store


class FreshnessPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.sqlite3"

    def policy(self, version="freshness-v1", review=10, suppress=20):
        return {
            "version": version,
            "rules": [{
                "category": "operational",
                "source_type": "hms-import",
                "review_after_days": review,
                "suppress_after_days": suppress,
            }],
        }

    def fact(self, store, created_at="2026-01-01T00:00:00Z"):
        item = store.remember("backup schedule operational", "hms-import:42", category="operational", t_valid="2026-01-01T00:00:00Z")
        self.admit(store, item)
        with store._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id=?", (created_at, item["id"]))
        return item["id"]

    def admit(self, store, item):
        # Freshness is assessed on eligible evidence; confirm the synthetic
        # source through the real repair path, never by relaxing the gate.
        repaired = store.provenance_repair(item["id"], user_confirmed=True)
        self.assertTrue(repaired["repair_applied"], repaired)
        self.assertEqual(repaired["classification"], "verified")

    def test_age_boundaries_are_review_then_suppression_without_mutation(self):
        store = Store(self.path, namespace="n", workspace="w", freshness_policy=self.policy())
        fact_id = self.fact(store)

        review = store.search("backup schedule", as_of="2026-01-11T00:00:00Z")
        self.assertEqual(review[0]["freshness_status"], "review")
        self.assertTrue(review[0]["freshness_review_required"])
        self.assertFalse(review[0]["freshness_suppressed"])

        suppressed = store.search("backup schedule", as_of="2026-01-21T00:00:00Z")
        self.assertEqual(suppressed, [])
        with store._connection() as db:
            persisted = db.execute("SELECT status, stale_status FROM memories WHERE id=?", (fact_id,)).fetchone()
        self.assertEqual(tuple(persisted), ("active", "current"))

    def test_explicit_as_of_changes_age_assessment_not_historical_validity(self):
        store = Store(self.path, namespace="n", workspace="w", freshness_policy=self.policy())
        self.fact(store)

        before_threshold = store.search("backup schedule", as_of="2026-01-10T00:00:00Z")
        at_threshold = store.search("backup schedule", as_of="2026-01-11T00:00:00Z")
        self.assertEqual(before_threshold[0]["freshness_status"], "current")
        self.assertEqual(at_threshold[0]["freshness_status"], "review")

    def test_policy_change_is_immediate_and_non_mutating(self):
        original = Store(self.path, namespace="n", workspace="w", freshness_policy=self.policy())
        fact_id = self.fact(original)
        changed = Store(self.path, namespace="n", workspace="w", freshness_policy=self.policy("freshness-v2", 5, 8))

        item = changed.search("backup schedule", as_of="2026-01-07T00:00:00Z")[0]
        self.assertEqual(item["freshness_policy_version"], "freshness-v2")
        self.assertEqual(item["freshness_status"], "review")
        self.assertTrue(item["provenance_complete"])
        with changed._connection() as db:
            status = db.execute("SELECT status, stale_status FROM memories WHERE id=?", (fact_id,)).fetchone()
        self.assertEqual(tuple(status), ("active", "current"))

    def test_category_and_source_type_must_both_match_and_unconfigured_is_default(self):
        configured = Store(self.path, namespace="n", workspace="w", freshness_policy=self.policy())
        item = configured.remember("backup schedule other", "user", category="operational", t_valid="2026-01-01T00:00:00Z")
        self.admit(configured, item)
        with configured._connection(write=True) as db:
            db.execute("UPDATE memories SET created_at=? WHERE id=?", ("2026-01-01T00:00:00Z", item["id"]))
        result = configured.search("backup schedule other", as_of="2026-02-01T00:00:00Z")
        self.assertEqual(result[0]["freshness_status"], "unconfigured")

        disabled = Store(self.path, namespace="n", workspace="w")
        self.assertEqual(disabled.search("backup schedule other", as_of="2026-02-01T00:00:00Z")[0]["freshness_status"], "unconfigured")


if __name__ == "__main__":
    unittest.main()
