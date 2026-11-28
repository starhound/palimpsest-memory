import subprocess
import tempfile
import unittest
from pathlib import Path

from palimpsest.knowledge_git import ApprovedGitRepositories, GitLimits, GitRefreshError
from palimpsest.knowledge_sources import KnowledgeSources
from palimpsest.security import Principal
from palimpsest.store import Store


class GitKnowledgeRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.test")
        self.git("config", "user.name", "Fixture")
        (self.repo / "one.txt").write_text("alpha\n")
        (self.repo / "same.txt").write_text("same\n")
        (self.repo / "edit.txt").write_text("before\n")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.aliases = ApprovedGitRepositories({"fixture": self.repo})

    def git(self, *args):
        return (
            subprocess.check_output(["git", "-C", str(self.repo), *args])
            .decode()
            .strip()
        )

    def test_add_edit_delete_rename_and_noop_are_commit_pinned(self):
        first = self.aliases.refresh("fixture", "HEAD")
        self.assertEqual(first.target_commit, self.git("rev-parse", "HEAD"))
        self.assertEqual(
            {f["path"] for f in first.files}, {"one.txt", "same.txt", "edit.txt"}
        )
        self.assertTrue(all(f["revision"] == first.target_commit for f in first.files))
        (self.repo / "one.txt").write_text("alpha changed\n")
        (self.repo / "edit.txt").write_text("after\n")
        self.git("mv", "same.txt", "renamed.txt")
        (self.repo / "added.txt").write_text("new\n")
        self.git("rm", "-qf", "one.txt")
        self.git("add", ".")
        self.git("commit", "-qm", "update")
        second = self.aliases.refresh(
            "fixture", "HEAD", indexed_commit=first.target_commit
        )
        self.assertEqual({c.status for c in second.changes}, {"A", "D", "M", "R"})
        renamed = next(f for f in second.files if f["path"] == "renamed.txt")
        self.assertEqual(renamed["external_id"], "same.txt")
        self.assertEqual(renamed["previous_path"], "same.txt")
        tombstone = next(f for f in second.files if f["path"] == "one.txt")
        self.assertTrue(tombstone["deleted"])
        noop = self.aliases.refresh(
            "fixture", "HEAD", indexed_commit=second.target_commit
        )
        self.assertEqual(noop.files, ())
        self.assertEqual(noop.changes, ())

    def test_secret_symlink_and_size_exclusions(self):
        (self.repo / ".env").write_text("KEY=bad\n")
        (self.repo / "huge.txt").write_text("x" * 20)
        (self.repo / "link.txt").symlink_to("one.txt")
        self.git("add", "-A")
        self.git("commit", "-qm", "unsafe")
        tiny = ApprovedGitRepositories(
            {"fixture": self.repo}, limits=GitLimits(max_blob_bytes=8)
        )
        snap = tiny.refresh("fixture", "HEAD")
        self.assertEqual(
            {f["path"] for f in snap.files}, {"one.txt", "same.txt", "edit.txt"}
        )

    def test_newly_oversized_revision_withdraws_the_old_indexed_blob(self):
        base = self.git("rev-parse", "HEAD")
        (self.repo / "one.txt").write_text(
            "this revision is above the configured limit"
        )
        self.git("add", "one.txt")
        self.git("commit", "-qm", "oversize")
        tiny = ApprovedGitRepositories(
            {"fixture": self.repo}, limits=GitLimits(max_blob_bytes=8)
        )
        snapshot = tiny.refresh(
            "fixture",
            "HEAD",
            indexed_commit=base,
            path_identities={"one.txt": "stable-document-id"},
        )
        self.assertEqual(len(snapshot.files), 1)
        self.assertTrue(snapshot.files[0]["deleted"])
        self.assertEqual(snapshot.files[0]["external_id"], "stable-document-id")
        self.assertEqual(snapshot.files[0]["metadata"]["excluded"], "oversize")

    def test_repo_languages_are_ingestible_and_exclusions_withdraw_old_chunks(self):
        (self.repo / "app.py").write_text("def answer():\n    return 'cedar'\n")
        (self.repo / "client.ts").write_text("export const answer = 'cedar';\n")
        (self.repo / "README.md").write_text("Cedar project notes.\n")
        (self.repo / "large.txt").write_text("small text before the size change\n")
        (self.repo / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff")
        self.git("add", "-A")
        self.git("commit", "-qm", "add source tree")
        first_snapshot = self.aliases.refresh("fixture", "HEAD")
        by_path = {item["path"]: item for item in first_snapshot.files}
        self.assertEqual(
            set(by_path),
            {
                "one.txt",
                "same.txt",
                "edit.txt",
                "app.py",
                "client.ts",
                "README.md",
                "large.txt",
            },
        )
        self.assertEqual(by_path["app.py"]["mime_type"], "text/plain")
        self.assertEqual(by_path["client.ts"]["mime_type"], "text/plain")
        self.assertEqual(by_path["README.md"]["mime_type"], "text/markdown")

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(
                Path(tmp) / "knowledge.db", namespace="repo-test", workspace="team"
            )
            knowledge = KnowledgeSources(store)
            knowledge.initialize()
            principal = Principal(
                "principal-1", "writer", "dev", "team", "admin", "credential-1"
            )
            source = knowledge.register_attached_source(
                receipt={
                    "provider": "local_git",
                    "principal": {
                        "agent": principal.agent,
                        "deployment": principal.deployment,
                        "workspace": principal.workspace,
                    },
                    "external_account_id": "fixture",
                    "credential_ref": "private-reference",
                    "authorized_at": "2026-11-04T00:00:00Z",
                    "method": "approved-local-alias",
                },
                label="Fixture",
                principal=principal,
            )
            source_id = source["source_id"]
            first = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source_id,
                    "expected_generation": 0,
                    "items": list(first_snapshot.files),
                    "replace_missing": True,
                },
                principal,
            )
            self.assertEqual(first["documents"], len(by_path))

            old_ids = {path: item["external_id"] for path, item in by_path.items()}
            (self.repo / "app.py").write_bytes(b"\x89PNG\r\n\x1a\n\xff")
            self.git("add", "app.py")
            self.git("commit", "-qm", "replace text with binary")
            second_snapshot = self.aliases.refresh(
                "fixture",
                "HEAD",
                indexed_commit=first_snapshot.target_commit,
                path_identities=old_ids,
            )
            binary_withdrawal = next(
                item for item in second_snapshot.files if item["path"] == "app.py"
            )
            self.assertTrue(binary_withdrawal["deleted"])
            self.assertEqual(binary_withdrawal["external_id"], old_ids["app.py"])
            second = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source_id,
                    "expected_generation": 1,
                    "items": list(second_snapshot.files),
                },
                principal,
            )
            self.assertEqual(second["withdrawn_documents"], 1)

            (self.repo / "large.txt").write_text("x" * 200)
            self.git("add", "large.txt")
            self.git("commit", "-qm", "oversize text")
            with store._connection() as db:
                active_ids = {
                    row["path"]: row["external_id"]
                    for row in db.execute(
                        "SELECT path,external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                        (source_id,),
                    ).fetchall()
                }
            limited = ApprovedGitRepositories(
                {"fixture": self.repo}, limits=GitLimits(max_blob_bytes=64)
            )
            oversized_snapshot = limited.refresh(
                "fixture",
                "HEAD",
                indexed_commit=second_snapshot.target_commit,
                path_identities=active_ids,
            )
            oversized = next(
                item for item in oversized_snapshot.files if item["path"] == "large.txt"
            )
            self.assertTrue(oversized["deleted"])
            self.assertEqual(oversized_snapshot.skipped_items, 1)
            self.assertEqual(oversized_snapshot.withdrawn_skipped_items, 1)
            third = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source_id,
                    "expected_generation": 2,
                    "items": list(oversized_snapshot.files),
                },
                principal,
            )
            self.assertEqual(third["withdrawn_documents"], 1)

            target = self.repo / "edit.txt"
            target.unlink()
            target.symlink_to("client.ts")
            self.git("add", "-A")
            self.git("commit", "-qm", "replace text with symlink")
            with store._connection() as db:
                active_ids = {
                    row["path"]: row["external_id"]
                    for row in db.execute(
                        "SELECT path,external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                        (source_id,),
                    ).fetchall()
                }
            symlink_snapshot = self.aliases.refresh(
                "fixture",
                "HEAD",
                indexed_commit=oversized_snapshot.target_commit,
                path_identities=active_ids,
            )
            symlink = next(
                item for item in symlink_snapshot.files if item["path"] == "edit.txt"
            )
            self.assertTrue(symlink["deleted"])
            fourth = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source_id,
                    "expected_generation": 3,
                    "items": list(symlink_snapshot.files),
                },
                principal,
            )
            self.assertEqual(fourth["withdrawn_documents"], 1)

            self.git("mv", "README.md", ".env")
            self.git("commit", "-qm", "hide source file")
            with store._connection() as db:
                current_ids = {
                    row["path"]: row["external_id"]
                    for row in db.execute(
                        "SELECT path,external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                        (source_id,),
                    ).fetchall()
                }
            third_snapshot = self.aliases.refresh(
                "fixture",
                "HEAD",
                indexed_commit=symlink_snapshot.target_commit,
                path_identities=current_ids,
            )
            env_withdrawal = next(
                item
                for item in third_snapshot.files
                if item["external_id"] == old_ids["README.md"]
            )
            self.assertTrue(env_withdrawal["deleted"])
            self.assertEqual(env_withdrawal["path"], ".env")
            fifth = knowledge.dispatch(
                "source_sync",
                {
                    "source_id": source_id,
                    "expected_generation": 4,
                    "items": list(third_snapshot.files),
                },
                principal,
            )
            self.assertEqual(fifth["withdrawn_documents"], 1)

    def test_only_operator_aliases_and_refs_are_accepted(self):
        with self.assertRaisesRegex(GitRefreshError, "not approved"):
            self.aliases.refresh("/tmp/other", "HEAD")
        with self.assertRaisesRegex(GitRefreshError, "invalid tracked ref"):
            self.aliases.refresh("fixture", "--upload-pack=evil")

    def test_force_push_or_missing_index_base_reconciles_full_target(self):
        snap = self.aliases.refresh(
            "fixture", "HEAD", indexed_commit="0" * 40, event_truncated=True
        )
        self.assertIsNone(snap.base_commit)
        self.assertTrue(snap.truncated_hint)
        self.assertEqual(len(snap.files), 3)
