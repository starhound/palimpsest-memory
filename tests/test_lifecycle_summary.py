import tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity

class LifecycleSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/"m.sqlite3")
        self.service=Service(self.store, require_principal=True)
        self.principal=Identity("agent","deploy","global")
    def test_summary_counts_lifecycle_states_without_content(self):
        verified=self.store.remember("verified lifecycle fact", "test")
        legacy=self.store.remember("legacy lifecycle fact", "test")
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_status='verified', provenance_complete=1 WHERE id=?", (verified["id"],))
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_status='legacy', provenance_complete=0 WHERE id=?", (legacy["id"],))
            db.execute("UPDATE memories SET conflict_status='unresolved' WHERE id=?", (legacy["id"],))
        summary=self.service.dispatch("lifecycle_summary", {}, principal=self.principal)
        self.assertEqual(summary["contract_version"], "lifecycle-v1")
        self.assertEqual(summary["counts"]["active"], 2)
        self.assertEqual(summary["provenance"]["legacy"], 1)
        self.assertEqual(summary["conflicts"]["unresolved"], 1)
        self.assertNotIn("content", summary)
        self.assertNotIn("source", summary)
    def test_summary_requires_principal(self):
        with self.assertRaises(Exception):
            self.service.dispatch("lifecycle_summary", {})

if __name__ == "__main__": unittest.main()
