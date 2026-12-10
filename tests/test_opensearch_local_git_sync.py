import subprocess
import tempfile
import unittest
from pathlib import Path

from palimpsest.knowledge_git import ApprovedGitRepositories, GitRefreshError
from palimpsest.opensearch_document_sync import OpenSearchDocumentSync
from tests.test_opensearch_document_sync import Backend


class LocalGitOpenSearchAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "approved-repo"
        self.root.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "fixture@example.invalid")
        self._git("config", "user.name", "Synthetic Fixture")
        self.repositories = ApprovedGitRepositories({"fixture-repo": self.root})
        self.backend = Backend()
        self.sync = OpenSearchDocumentSync(self.backend, "namespace-a", "workspace-a", "source-a")
        self.principal = {"agent": "agent-a", "deployment": "deployment-a", "workspace": "workspace-a"}

    def _git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def _commit(self, message):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "HEAD")

    def test_syncs_only_approved_local_snapshot_items_with_explicit_scope(self):
        (self.root / "notes.txt").write_text("synthetic approved evidence", encoding="utf-8")
        (self.root / ".env").write_text("synthetic-secret", encoding="utf-8")
        commit = self._commit("fixture")

        from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter

        adapter = LocalGitOpenSearchAdapter(
            self.repositories,
            self.sync,
            alias="fixture-repo",
            namespace="namespace-a",
            workspace="workspace-a",
            source_id="source-a",
            principal_scope=self.principal,
        )
        result = adapter.sync(principal=self.principal, ref="HEAD")

        self.assertEqual(result["created"], 1)
        row = next(iter(self.backend.docs.values()))["_source"]
        self.assertEqual((row["namespace"], row["workspace"], row["source_id"]),
                         ("namespace-a", "workspace-a", "source-a"))
        self.assertEqual(row["external_id"], "notes.txt")
        self.assertEqual(row["source_revision"], commit)
        self.assertEqual(row["acl"], ['{"agent":"agent-a","deployment":"deployment-a","workspace":"workspace-a"}'])
        self.assertNotIn("synthetic-secret", str(self.backend.docs))

    def test_explicit_local_deletion_withdraws_only_deleted_item(self):
        (self.root / "keep.txt").write_text("keep", encoding="utf-8")
        (self.root / "remove.txt").write_text("remove", encoding="utf-8")
        first_commit = self._commit("initial")
        from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter
        adapter = LocalGitOpenSearchAdapter(
            self.repositories, self.sync, alias="fixture-repo",
            namespace="namespace-a", workspace="workspace-a", source_id="source-a",
            principal_scope=self.principal,
        )
        adapter.sync(principal=self.principal, ref="HEAD")

        (self.root / "remove.txt").unlink()
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "remove one item")
        second_commit = self._git("rev-parse", "HEAD")
        result = adapter.sync(principal=self.principal, ref="HEAD", indexed_commit=first_commit)

        self.assertEqual(result["deleted"], 1)
        rows = {doc["_source"]["external_id"]: doc["_source"] for doc in self.backend.docs.values()}
        self.assertEqual(rows["keep.txt"]["state"], "active")
        self.assertEqual(rows["keep.txt"]["source_revision"], first_commit)
        self.assertEqual(rows["remove.txt"]["state"], "withdrawn")
        self.assertEqual(rows["remove.txt"]["source_revision"], second_commit)
        self.assertNotIn("content", rows["remove.txt"])

    def test_rejects_scope_mismatch_and_unapproved_alias_before_writes(self):
        from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter
        with self.assertRaises(ValueError):
            LocalGitOpenSearchAdapter(
                self.repositories, self.sync, alias="fixture-repo",
                namespace="other", workspace="workspace-a", source_id="source-a",
                principal_scope=self.principal,
            )
        adapter = LocalGitOpenSearchAdapter(
            self.repositories, self.sync, alias="not-approved",
            namespace="namespace-a", workspace="workspace-a", source_id="source-a",
            principal_scope=self.principal,
        )
        with self.assertRaises(GitRefreshError):
            adapter.sync(principal=self.principal, ref="HEAD")
        self.assertEqual(self.backend.docs, {})

    def test_rejects_principal_scope_mismatch_before_snapshot_or_writes(self):
        from adapters.opensearch_local_git_sync import LocalGitOpenSearchAdapter
        adapter = LocalGitOpenSearchAdapter(
            self.repositories, self.sync, alias="fixture-repo",
            namespace="namespace-a", workspace="workspace-a", source_id="source-a",
            principal_scope=self.principal,
        )
        with self.assertRaises(PermissionError):
            adapter.sync(principal={"agent": "agent-a", "deployment": "deployment-a", "workspace": "other"}, ref="HEAD")
        self.assertEqual(self.backend.docs, {})


if __name__ == "__main__":
    unittest.main()
