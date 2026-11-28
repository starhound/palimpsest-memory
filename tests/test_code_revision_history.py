"""Metadata-only, scope-bound code index revision history."""
import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CodeRevisionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "--initial-branch=main")
        self.source = self.repo / "sample.py"
        self.source.write_text("def cedar():\n    return 1\n\ndef gone():\n    return 0\n", encoding="utf-8")
        self.git("add", "sample.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "first")
        self.store = Store(root / "memory.sqlite3", namespace="history", workspace="test")
        self.service = Service(self.store)
        self.owner = Identity("owner", "deployment", "test")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True,
                                       stderr=subprocess.DEVNULL).strip()

    def index(self):
        return self.service.dispatch("code_index_repository", {"path": str(self.repo)},
                                     principal=self.owner)

    def snapshots(self, principal=None):
        return self.service.dispatch("code_revision_snapshots", {"path": str(self.repo)},
                                     principal=principal or self.owner)

    def test_history_schema_is_lazy_and_service_compare_is_metadata_only(self):
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'index_history_%'").fetchone()[0], 0)
        empty = self.snapshots()
        self.assertFalse(empty["historical_content_available"])
        with self.store.read_connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE name LIKE 'index_history_%'").fetchone()[0], 0)

        first = self.index()
        first_id = first["revision_history"]["snapshot_id"]
        renamed = self.repo / "renamed.py"
        self.source.rename(renamed)
        self.git("add", "-A")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "rename")
        renamed_receipt = self.index()["revision_history"]
        rename_diff = self.service.dispatch("code_revision_compare", {
            "path": str(self.repo), "from_snapshot_id": first_id,
            "to_snapshot_id": renamed_receipt["snapshot_id"],
        }, principal=self.owner)
        self.assertEqual(rename_diff["changes"]["files"]["renamed"][0]["from"]["path"], "sample.py")
        self.assertEqual(rename_diff["changes"]["files"]["renamed"][0]["to"]["path"], "renamed.py")
        renamed.write_text("def birch():\n    return 3\n", encoding="utf-8")
        self.git("add", "renamed.py")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "change symbols")
        second = self.index()
        second_id = second["revision_history"]["snapshot_id"]
        listed = self.snapshots()
        self.assertEqual([x["snapshot_id"] for x in listed["snapshots"]],
                         [second_id, renamed_receipt["snapshot_id"], first_id])
        self.assertFalse(listed["historical_content_available"])
        comparison = self.service.dispatch("code_revision_compare", {
            "path": str(self.repo), "from_snapshot_id": first_id,
            "to_snapshot_id": second_id,
        }, principal=self.owner)
        self.assertFalse(comparison["historical_content_available"])
        self.assertFalse(comparison["truncated"])
        self.assertIn("birch", {row["name"] for row in comparison["changes"]["symbols"]["added"]})
        self.assertIn("cedar", {row["name"] for row in comparison["changes"]["symbols"]["removed"]})
        self.assertIn("gone", {row["name"] for row in comparison["changes"]["symbols"]["removed"]})
        serialized = json.dumps(comparison)
        self.assertNotIn("return 1", serialized)
        self.assertNotIn("return 3", serialized)
        with self.store.read_connection() as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(index_history_files)")}
            self.assertNotIn("source", columns)
            self.assertNotIn("content", columns)
        reopened = Service(Store(self.store._path, namespace="history", workspace="test"))
        self.assertEqual(reopened.dispatch("code_revision_snapshots", {
            "path": str(self.repo),
        }, principal=self.owner)["snapshots"][0]["snapshot_id"], second_id)

    def test_history_is_principal_scoped_and_unknown_ids_do_not_read_current_source(self):
        first = self.index()
        other = Identity("other", "deployment", "test")
        self.assertEqual(self.snapshots(other)["snapshots"], [])
        before = self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner)
        with self.assertRaises(ValueError):
            self.service.dispatch("code_revision_compare", {
                "path": str(self.repo), "from_snapshot_id": "missing",
                "to_snapshot_id": "missing",
            }, principal=self.owner)
        self.assertEqual(self.service.dispatch("code_index_status", {"path": str(self.repo)}, principal=self.owner), before)

        second_repo = self.repo.parent / "another-repo"
        second_repo.mkdir()
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(second_repo)], check=True)
        (second_repo / "same.py").write_text("def cedar(): return 99\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(second_repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(second_repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "commit", "-qm", "same name"], check=True)
        second = self.service.dispatch("code_index_repository", {"path": str(second_repo)},
                                       principal=self.owner)
        with self.assertRaisesRegex(PermissionError, "do not belong"):
            self.service.dispatch("code_revision_compare", {
                "path": str(second_repo), "from_snapshot_id": first["revision_history"]["snapshot_id"],
                "to_snapshot_id": second["revision_history"]["snapshot_id"],
            }, principal=self.owner)

    def test_history_limit_is_reported_without_aborting_explicit_index(self):
        import palimpsest.repository_history as history
        with patch.object(history, "MAX_SNAPSHOT_RECORDS", 1):
            result = self.index()
        receipt = result["revision_history"]
        self.assertEqual(receipt["manifest_state"], "unavailable_limit")
        self.assertIsNone(receipt["manifest_sha256"])
        self.assertGreater(result["file_count"], 0)
        self.assertEqual(receipt["index_coverage"]["status"], "complete")
        listed = self.snapshots()
        self.assertEqual(listed["snapshots"][0]["manifest_state"], "unavailable_limit")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.service.dispatch("code_revision_compare", {
                "path": str(self.repo), "from_snapshot_id": receipt["snapshot_id"],
                "to_snapshot_id": receipt["snapshot_id"],
            }, principal=self.owner)

    def test_history_never_labels_excluded_tracked_paths_as_complete_coverage(self):
        (self.repo / ".env.local").write_text("secret=not-indexed\n", encoding="utf-8")
        self.git("add", ".env.local")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "excluded path")
        result = self.index()["revision_history"]
        self.assertEqual(result["index_coverage"]["status"], "partial")
        self.assertEqual(result["index_coverage"]["scope"], "eligible_tracked_paths_plus_explicit_selection")
        self.assertEqual(result["index_coverage"]["excluded_path_count"], 1)
        snapshot = self.snapshots()["snapshots"][0]
        self.assertEqual(snapshot["index_coverage"]["status"], "partial")

    def test_registered_mcp_revision_tools_call_service(self):
        import adapters.palimpsest_mcp as adapter
        from tests.test_search_pagination_transports import _payload

        first = self.index()["revision_history"]["snapshot_id"]

        class BoundService:
            def dispatch(_self, operation, args):
                return self.service.dispatch(operation, args, principal=self.owner)

        with patch("adapters.palimpsest_mcp._service", BoundService()):
            listed = _payload(asyncio.run(adapter.mcp.call_tool(
                "code_revision_snapshots", {"path": str(self.repo)}
            )))
            self.assertEqual(listed["snapshots"][0]["snapshot_id"], first)
            compared = _payload(asyncio.run(adapter.mcp.call_tool(
                "code_revision_compare", {
                    "path": str(self.repo), "from_snapshot_id": first,
                    "to_snapshot_id": first,
                }
            )))
            self.assertFalse(compared["historical_content_available"])


if __name__ == "__main__":
    unittest.main()
