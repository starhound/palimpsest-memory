import tempfile
import unittest
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class FreshnessScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        policy = {"version": "scan-policy-v1", "rules": [{
            "category": "operational", "source_type": "hms-import",
            "review_after_days": 10, "suppress_after_days": 20,
        }]}
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3", namespace="n", workspace="w", freshness_policy=policy)
        self.service = Service(self.store)
        self.principal = Identity("agent", "deploy", "w")

    def _fact(self, content, category="operational", source="hms-import:source", **values):
        item = self.store.remember(content, source, category=category, t_valid="2026-01-01T00:00:00Z")
        with self.store._connection(write=True) as db:
            assignments = ",".join(f"{key}=?" for key in values)
            if assignments:
                db.execute(f"UPDATE memories SET {assignments} WHERE id=?", (*values.values(), item["id"]))
        return item

    def test_scan_is_evidence_bearing_content_free_and_non_mutating(self):
        aged = self._fact("an old mutable fact", created_at="2026-01-01T00:00:00Z", provenance_ref="turn:source", provenance_version="v1")
        changed = self._fact("changed source fact", created_at="2026-01-01T00:00:00Z", stale_status="superseded", stale_source_version="v2", stale_checked_at="2026-01-15T00:00:00Z")
        expired = self._fact("expired validity fact", created_at="2026-01-01T00:00:00Z", t_invalid="2026-01-15T00:00:00Z")

        report = self.service.dispatch("freshness_scan", {"as_of": "2026-01-21T00:00:00Z", "limit": 20}, principal=self.principal)
        self.assertEqual(report["contract_version"], "freshness-scan-v1")
        self.assertEqual(report["policy_version"], "scan-policy-v1")
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["content_included"])
        findings = {row["fact_id"]: row for row in report["findings"]}
        self.assertEqual(set(findings), {aged["id"], changed["id"], expired["id"]})
        self.assertIn("age_threshold_suppressed", findings[aged["id"]]["reasons"])
        self.assertEqual(findings[aged["id"]]["evidence_refs"]["source_ref"], "turn:source")
        self.assertEqual(findings[aged["id"]]["evidence_refs"]["source_version"], "v1")
        self.assertIn("source_evidence_superseded", findings[changed["id"]]["reasons"])
        self.assertIn("validity_window_ended", findings[expired["id"]]["reasons"])
        self.assertNotIn("content", findings[aged["id"]])
        with self.store._connection() as db:
            states = db.execute("SELECT id,status,stale_status FROM memories WHERE id IN (?,?,?)", (aged["id"], changed["id"], expired["id"])).fetchall()
        self.assertEqual({row["id"]: (row["status"], row["stale_status"]) for row in states}, {
            aged["id"]: ("active", "current"),
            changed["id"]: ("active", "superseded"),
            expired["id"]: ("active", "current"),
        })

    def test_scan_uses_as_of_and_excludes_permanently_ineligible_categories(self):
        old = self._fact("reviewable aging fact", created_at="2026-01-01T00:00:00Z")
        protected = [self._fact(f"protected {category}", category=category, source="user", created_at="2026-01-01T00:00:00Z") for category in ("secret", "prompt_injection", "do_not_remember", "query_negative")]

        early = self.store.freshness_scan(as_of="2026-01-10T00:00:00Z")
        later = self.store.freshness_scan(as_of="2026-01-11T00:00:00Z")
        self.assertNotIn(old["id"], [x["fact_id"] for x in early["findings"]])
        self.assertIn(old["id"], [x["fact_id"] for x in later["findings"]])
        self.assertFalse(set(x["fact_id"] for x in later["findings"]) & {x["id"] for x in protected})

    def test_scan_limit_is_bounded_and_deterministic(self):
        self._fact("first aging fact", created_at="2026-01-01T00:00:00Z")
        self._fact("second aging fact", created_at="2026-01-01T00:00:00Z")
        a = self.store.freshness_scan(limit=1, as_of="2026-01-21T00:00:00Z")
        b = self.store.freshness_scan(limit=1, as_of="2026-01-21T00:00:00Z")
        self.assertEqual(a, b)
        self.assertEqual(len(a["findings"]), 1)
        self.assertTrue(a["truncated"])


if __name__ == "__main__":
    unittest.main()
