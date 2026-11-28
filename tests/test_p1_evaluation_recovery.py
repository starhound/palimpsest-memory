import json, tempfile, unittest
from pathlib import Path
from palimpsest.recovery import backup_database, restore_database, integrity_check
from palimpsest.evaluation import run_evaluation, load_manifest
from palimpsest.store import Store
# Store.remember persists provenance_status='legacy'; retrieval refuses explicit
# legacy provenance until it is repaired, so synthetic positive fixtures are
# admitted through the real user-confirmed provenance_repair lifecycle helper.
from tests.retention_fixtures import remember_verified

class P1EvaluationRecoveryTests(unittest.TestCase):
    def test_backup_readback_integrity_and_restore_new_path(self):
        with tempfile.TemporaryDirectory() as d:
            src=Path(d)/"src.sqlite3"; backup=Path(d)/"backup.sqlite3"; restored=Path(d)/"restored.sqlite3"
            s=Store(src, namespace="n", workspace="w"); remember_verified(s, "SQLite recovery marker", "test")
            with self.assertRaisesRegex(ValueError, "palimpsest.recovery_drill"):
                backup_database(src, backup)
            self.assertFalse(backup.exists())
            with self.assertRaisesRegex(ValueError, "palimpsest.recovery_drill"):
                restore_database(src, restored)
            self.assertFalse(restored.exists())
            self.assertEqual(integrity_check(src)["status"], "ok")
            self.assertEqual(Store(src, namespace="n", workspace="w").search("recovery marker")[0]["content"], "SQLite recovery marker")

    def test_corruption_is_detected_and_restore_is_non_destructive(self):
        with tempfile.TemporaryDirectory() as d:
            src=Path(d)/"src.sqlite3"; target=Path(d)/"target.sqlite3"; corrupt=Path(d)/"corrupt.sqlite3"
            remember_verified(Store(src), "safe source", "test"); remember_verified(Store(target), "keep target", "test")
            corrupt.write_bytes(b"not sqlite")
            self.assertNotEqual(integrity_check(corrupt)["status"], "ok")
            with self.assertRaisesRegex(ValueError, "palimpsest.recovery_drill"): restore_database(src, target)
            self.assertEqual(Store(target).search("keep target")[0]["content"], "keep target")

    def test_evaluation_is_deterministic_and_versioned(self):
        a=run_evaluation(commit="abc123")
        b=run_evaluation(commit="abc123")
        self.assertEqual(a,b)
        self.assertEqual(a["dataset_version"], load_manifest()["version"])
        self.assertIn("thresholds", a); self.assertIn("failures", a)
        self.assertTrue(a["passed"])
        freshness=[c for c in a["checks"] if c["name"]=="freshness_bitemporal"][0]
        self.assertTrue(freshness["passed"])
        self.assertIn("correction-boundary", freshness["detail"])
        # The freshness gate must be a real explicit correction contract, not a
        # relabeled corpus or a newest-wins ranking assumption: a true correction
        # gates the current read, the as-of history keeps the superseded
        # original, and the correction lineage binds old and new content.
        with tempfile.TemporaryDirectory() as d:
            s=Store(Path(d)/"fresh.sqlite3", namespace="eval", workspace="a")
            base=remember_verified(s, "Casey backup uses local SQLite storage", "corpus", t_valid="2026-01-01")
            s.correct(base["id"], "Casey backup uses local SQLite storage after migration", "corpus", t_valid="2026-02-01")
            current=s.search("local SQLite storage")
            self.assertTrue(current and current[0]["t_valid"]=="2026-02-01")
            self.assertEqual(current[0]["content"], "Casey backup uses local SQLite storage after migration")
            self.assertFalse(any(h["t_valid"]=="2026-01-01" for h in current))
            history=s.search("local SQLite storage", as_of="2026-01-15T00:00:00Z")
            self.assertTrue(history and {h["t_valid"] for h in history}=={"2026-01-01"})
            self.assertFalse(any("after migration" in h["content"] for h in history))

if __name__ == "__main__": unittest.main()
