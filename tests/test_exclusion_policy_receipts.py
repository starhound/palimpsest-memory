"""Versioned exclusion-policy receipts and explicit refresh behavior."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import code_index
from palimpsest.code_index import (
    CodeIndex,
    ExclusionPolicyChangedDuringIndex,
    ExclusionPolicyRefreshRequired,
)
from palimpsest.store import Store


class ExclusionPolicyReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self._write("src/eligible.py", "def eligible_symbol(): return 1\n")
        self._write("vendor/lib.py", "def vendor_symbol(): return 2\n")
        self._write(".env.local", "TOKEN=do-not-index\n")
        self._write("generated/out.py", "def generated_symbol(): return 3\n")
        self._write("binary.dat", "\x00binary\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "baseline",
            ],
            check=True,
        )
        self.index = CodeIndex(Store(Path(self.temp.name) / "memory.sqlite3"))

    def _write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_commit_receipt_reports_partial_inventory_truthfully(self):
        result = self.index.index_repository(str(self.repo))
        self.assertEqual(result["coverage"]["tracked_path_count"], 5)
        self.assertEqual(result["coverage"]["policy_eligible_path_count"], 2)
        self.assertEqual(result["coverage"]["excluded_path_count"], 3)
        self.assertEqual(result["coverage"]["indexed_path_count"], 1)
        self.assertEqual(result["coverage"]["unavailable_path_count"], 1)
        self.assertTrue(result["coverage"]["partial"])
        self.assertFalse(
            self.index.status(str(self.repo))["exclusion_policy"]["refresh_required"]
        )

    def test_policy_drift_is_visible_and_reads_require_explicit_refresh(self):
        self.index.index_repository(str(self.repo))
        with patch.object(
            code_index, "_EXCLUDED_PARTS", code_index._EXCLUDED_PARTS | {"src"}
        ):
            policy = self.index.status(str(self.repo))["exclusion_policy"]
            self.assertTrue(policy["refresh_required"])
            self.assertEqual(policy["refresh_reason"], "exclusion_policy_changed")
            self.assertEqual(policy["indexed_coverage"]["indexed_path_count"], 1)
            with self.assertRaises(ExclusionPolicyRefreshRequired):
                self.index.symbol_search(
                    str(self.repo), qualified_name_prefix="eligible"
                )
            refreshed = self.index.index_repository(str(self.repo))
            self.assertEqual(refreshed["file_count"], 0)
            self.assertEqual(refreshed["coverage"]["indexed_path_count"], 0)
            self.assertFalse(
                self.index.status(str(self.repo))["exclusion_policy"][
                    "refresh_required"
                ]
            )

    def test_newly_included_path_waits_for_explicit_refresh(self):
        self.index.index_repository(str(self.repo))
        self.assertEqual(self.index.symbol("vendor_symbol"), [])
        with patch.object(
            code_index, "_EXCLUDED_PARTS", code_index._EXCLUDED_PARTS - {"vendor"}
        ):
            self.assertTrue(
                self.index.status(str(self.repo))["exclusion_policy"][
                    "refresh_required"
                ]
            )
            with self.assertRaises(ExclusionPolicyRefreshRequired):
                self.index.symbol_search(str(self.repo), qualified_name_prefix="vendor")
            refreshed = self.index.index_repository(str(self.repo))
            self.assertIn(
                "vendor_symbol",
                [row["name"] for row in self.index.symbol("vendor_symbol")],
            )
            self.assertEqual(refreshed["coverage"]["excluded_path_count"], 2)

    def test_policy_change_during_index_preserves_previous_snapshot(self):
        original = self.index.index_repository(str(self.repo))
        with self.index._conn(write=False) as db:
            rid = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            before = db.execute(
                "SELECT version,snapshot FROM code_upstream_backends WHERE repository_id=?",
                (rid,),
            ).fetchone()

        receipt = CodeIndex._exclusion_policy_receipt()
        changed = {**receipt, "fingerprint": "0" * 64}
        with patch.object(
            CodeIndex, "_exclusion_policy_receipt", side_effect=[receipt, changed]
        ):
            with self.assertRaises(ExclusionPolicyChangedDuringIndex):
                self.index.index_repository(str(self.repo))

        with self.index._conn(write=False) as db:
            after = db.execute(
                "SELECT version,snapshot FROM code_upstream_backends WHERE repository_id=?",
                (rid,),
            ).fetchone()
            count = db.execute(
                "SELECT count(*) FROM code_files WHERE repository_id=?", (rid,)
            ).fetchone()[0]
        self.assertEqual(tuple(after), tuple(before))
        self.assertEqual(count, original["file_count"])

    def test_missing_or_legacy_receipt_is_inspectable_but_requires_refresh(self):
        self.index.index_repository(str(self.repo))
        with self.index._conn() as db:
            rid = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            db.execute(
                "UPDATE code_upstream_backends SET snapshot=? WHERE repository_id=?",
                ('{"version":"parser-cache-v1","fingerprints":{}}', rid),
            )
        status = self.index.status(str(self.repo))["exclusion_policy"]
        self.assertTrue(status["refresh_required"])
        self.assertEqual(status["refresh_reason"], "policy_receipt_missing")
        with self.assertRaises(ExclusionPolicyRefreshRequired):
            self.index._indexed_repo()
        self.index.index_repository(str(self.repo))
        self.assertFalse(
            self.index.status(str(self.repo))["exclusion_policy"]["refresh_required"]
        )


if __name__ == "__main__":
    unittest.main()
