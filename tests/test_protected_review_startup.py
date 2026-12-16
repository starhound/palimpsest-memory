"""Protected review opt-in schema must not perturb legacy/0.19 startup evidence."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.security import CredentialRegistry
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


def _snapshot(db_path):
    connection = sqlite3.connect(db_path)
    try:
        def rows(table):
            return [tuple(row) for row in connection.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid')]

        return {
            "objects": [tuple(row) for row in connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master "
                "WHERE sql IS NOT NULL ORDER BY type,name")],
            "memories": rows("memories"),
            "corrections": rows("correction_events"),
            "memory_fts": rows("memory_fts"),
        }
    finally:
        connection.close()


class ProtectedReviewStartupCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "legacy.sqlite3"
        store = Store(self.db, namespace="synthetic", workspace="global")
        service = Service(store, require_principal=True, protected_review=False)
        service.security.provision(
            "legacy-agent", "synthetic", "global", role="read-write")
        original = remember_verified(
            store, "Legacy 0.19 record with revision history.", "legacy-source")
        store.correct(
            original["id"], "Revised legacy record for revision count.",
            "legacy-correction")
        self.legacy_snapshot = _snapshot(self.db)
        self.assertNotIn("protected_review_grants", {
            row[1] for row in self.legacy_snapshot["objects"]})

    def test_legacy_startup_keeps_019_evidence_and_protected_is_opt_in(self):
        # Reopening in legacy mode is a pure no-op on schema and rows.
        Service(Store(self.db, namespace="synthetic", workspace="global"),
                require_principal=True, protected_review=False)
        self.assertEqual(_snapshot(self.db), self.legacy_snapshot)

        # Opt-in protected startup adds only its grant table.
        Service(Store(self.db, namespace="synthetic", workspace="global"),
                require_principal=True, protected_review=True)
        protected_snapshot = _snapshot(self.db)
        self.assertIn("protected_review_grants", {
            row[1] for row in protected_snapshot["objects"]})
        self.assertEqual(protected_snapshot["memories"],
                         self.legacy_snapshot["memories"])
        self.assertEqual(protected_snapshot["corrections"],
                         self.legacy_snapshot["corrections"])
        self.assertEqual(protected_snapshot["memory_fts"],
                         self.legacy_snapshot["memory_fts"])

        # Protected reopen is idempotent; legacy validation tolerates the
        # exact optional table without removing or altering legacy rows.
        Service(Store(self.db, namespace="synthetic", workspace="global"),
                require_principal=True, protected_review=True)
        Service(Store(self.db, namespace="synthetic", workspace="global"),
                require_principal=True, protected_review=False)
        self.assertEqual(_snapshot(self.db), protected_snapshot)

    def test_interrupted_protected_startup_rolls_back_and_retry_preserves_records(self):
        original_ensure = CredentialRegistry.ensure_schema

        def interrupted(self):
            original_ensure(self)
            if self.protected_review:
                raise RuntimeError("interrupted after grant table creation")

        with patch.object(CredentialRegistry, "ensure_schema", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                Service(
                    Store(self.db, namespace="synthetic", workspace="global"),
                    require_principal=True, protected_review=True)
        # The interrupted transaction rolled the DDL back: exact 0.19/legacy
        # object set, memory rows and correction/revision rows remain intact.
        self.assertEqual(_snapshot(self.db), self.legacy_snapshot)

        Service(Store(self.db, namespace="synthetic", workspace="global"),
                require_principal=True, protected_review=True)
        retried = _snapshot(self.db)
        self.assertIn("protected_review_grants", {
            row[1] for row in retried["objects"]})
        self.assertEqual(retried["memories"], self.legacy_snapshot["memories"])
        self.assertEqual(retried["corrections"],
                         self.legacy_snapshot["corrections"])
        self.assertEqual(retried["memory_fts"],
                         self.legacy_snapshot["memory_fts"])


if __name__ == "__main__":
    unittest.main()
