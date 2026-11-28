"""Preview-bound untracked additions remain explicit and scope-safe."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store


class CodeUntrackedIngestionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repository"
        self.repo.mkdir()
        subprocess.run(
            ["git", "init", "-q", "--initial-branch=main", str(self.repo)], check=True
        )
        (self.repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        (self.repo / "base.py").write_text(
            "def base_symbol(): return 1\n", encoding="utf-8"
        )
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
        self.db = self.root / "memory.sqlite3"
        self.service = Service(
            Store(self.db, namespace="untracked", workspace="fixture")
        )
        self.index = self.service.code_index
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        issued = self.service.security.provision(
            "agent-a", "deployment-a", "fixture", role="read-write"
        )
        self.principal = self.service.security.authenticate(
            issued["token"], workspace="fixture"
        )

    def preview(self, **args):
        return self.service.dispatch(
            "code_untracked_preview",
            {"repository": str(self.repo), **args},
            principal=self.principal,
        )

    def _index_snapshot(self):
        with self.index._conn(write=False) as db:
            return {
                "files": [
                    tuple(row)
                    for row in db.execute(
                        "SELECT path,hash,size,language,revision FROM code_files ORDER BY path"
                    )
                ],
                "symbols": [
                    tuple(row)
                    for row in db.execute(
                        "SELECT f.path,s.name,s.qualified_name,s.line,s.end_line FROM code_symbols s "
                        "JOIN code_files f ON f.id=s.file_id ORDER BY f.path,s.line,s.qualified_name"
                    )
                ],
                "edges": [
                    tuple(row)
                    for row in db.execute(
                        "SELECT f.path,e.target_name,e.kind,e.line FROM code_edges e "
                        "JOIN code_files f ON f.id=e.file_id ORDER BY f.path,e.line,e.kind"
                    )
                ],
            }

    def _refresh(self, paths, token, principal=None):
        return self.service.dispatch(
            "code_untracked_index",
            {
                "repository": str(self.repo),
                "untracked_paths": paths,
                "preview_token": token,
            },
            principal=principal or self.principal,
        )

    def test_preview_is_readonly_and_default_index_ignores_untracked_files(self):
        (self.repo / "new_source.py").write_text(
            "def untracked_symbol(): return 2\n", encoding="utf-8"
        )
        before = self._index_snapshot()
        original = self.index._read_source
        reads = []

        def observed(root, relative, **kwargs):
            reads.append(relative)
            return original(root, relative, **kwargs)

        with patch.object(self.index, "_read_source", side_effect=observed):
            preview = self.preview()
        self.assertTrue(preview["read_only"])
        self.assertEqual(
            preview["eligible_paths"], [{"path": "new_source.py", "size": 33}]
        )
        self.assertEqual(reads, ["new_source.py"])
        self.assertEqual(self._index_snapshot(), before)
        self.assertEqual(self.index.symbol("untracked_symbol"), [])

    def test_cli_preview_is_informational_and_cli_index_repreviews_in_process(self):
        from palimpsest import cli

        (self.repo / "cli_candidate.py").write_text(
            "def cli_candidate_symbol(): return 9\n", encoding="utf-8"
        )
        common = [
            "palimpsest",
            "--db",
            str(self.db),
            "--namespace",
            "untracked",
            "--workspace",
            "fixture",
        ]
        missing_parent_db = self.root / "preview-only" / "memory.sqlite3"
        preview_args = [
            "palimpsest",
            "--db",
            str(missing_parent_db),
            "--namespace",
            "untracked",
            "--workspace",
            "fixture",
            "code_untracked_preview",
            str(self.repo),
        ]
        preview_stdout = io.StringIO()
        with patch.object(sys, "argv", preview_args):
            with contextlib.redirect_stdout(preview_stdout):
                cli.main()
        preview = json.loads(preview_stdout.getvalue())
        self.assertTrue(preview["read_only"])
        self.assertEqual(preview["authorization"], "informational_only")
        self.assertEqual(len(preview["policy_fingerprint"]), 64)
        self.assertNotIn("preview_token", preview)
        self.assertFalse(missing_parent_db.parent.exists())
        self.assertEqual(self.index.symbol("cli_candidate_symbol"), [])

        index_stdout = io.StringIO()
        with patch.object(
            sys,
            "argv",
            common
            + [
                "code_untracked_index",
                str(self.repo),
                "--untracked-path",
                "cli_candidate.py",
                "--confirm",
            ],
        ):
            with contextlib.redirect_stdout(index_stdout):
                cli.main()
        result = json.loads(index_stdout.getvalue())
        self.assertEqual(
            result["reviewed_preview"]["selected_paths"], ["cli_candidate.py"]
        )
        self.assertTrue(result["reviewed_preview"]["confirmed"])
        self.assertEqual(
            result["reviewed_preview"]["confirmation_scope"],
            "current_path_list_and_repository_revision",
        )
        self.assertEqual(result["index_result"]["untracked_file_count"], 1)
        self.assertTrue(self.index.symbol("cli_candidate_symbol"))

    def test_cli_preview_subprocess_does_not_create_database_or_parent(self):
        (self.repo / "candidate.py").write_text(
            "def candidate(): return 1\n", encoding="utf-8"
        )
        missing_db = self.root / "never-created" / "memory.sqlite3"
        project_root = Path(__file__).resolve().parents[1]
        environment = dict(os.environ, PYTHONPATH=str(project_root))
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(missing_db),
                "--namespace",
                "untracked",
                "--workspace",
                "fixture",
                "code_untracked_preview",
                str(self.repo),
            ],
            cwd=project_root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["authorization"], "informational_only")
        self.assertFalse(missing_db.parent.exists())

    def test_preview_obeys_exclusions_nested_repositories_and_safe_file_bounds(self):
        (self.repo / "safe_a.py").write_text(
            "def safe_a(): return 1\n", encoding="utf-8"
        )
        (self.repo / "safe_b.py").write_text(
            "def safe_b(): return 2\n", encoding="utf-8"
        )
        (self.repo / "ignored.py").write_text(
            "def ignored_symbol(): pass\n", encoding="utf-8"
        )
        (self.repo / "config.secret.py").write_text("never read\n", encoding="utf-8")
        (self.repo / ".env.local").write_text("never read\n", encoding="utf-8")
        generated = self.repo / "generated"
        generated.mkdir()
        (generated / "output.py").write_text("never read\n", encoding="utf-8")
        (self.repo / "large.py").write_bytes(b"x" * (self.index.MAX_SOURCE_BYTES + 1))
        outside = self.root / "outside.py"
        outside.write_text("def symlink_target(): pass\n", encoding="utf-8")
        (self.repo / "linked.py").symlink_to(outside)
        nested = self.repo / "nested"
        nested.mkdir()
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        (nested / "nested_source.py").write_text(
            "def nested_source(): pass\n", encoding="utf-8"
        )

        original = self.index._read_source
        reads = []

        def observed(root, relative, **kwargs):
            reads.append(relative)
            return original(root, relative, **kwargs)

        with patch.object(self.index, "_read_source", side_effect=observed):
            first = self.preview(limit=1)
            second = self.preview(
                offset=1, limit=1, preview_token=first["preview_token"]
            )
        shown = {
            item["path"] for item in first["eligible_paths"] + second["eligible_paths"]
        }
        self.assertEqual(shown, {"safe_a.py", "safe_b.py"})
        self.assertEqual(first["next_offset"], 1)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(first["preview_token"], second["preview_token"])
        self.assertNotIn("ignored.py", reads)
        self.assertNotIn("config.secret.py", reads)
        self.assertNotIn(".env.local", reads)
        self.assertNotIn("generated/output.py", reads)
        self.assertNotIn("nested/nested_source.py", reads)
        self.assertNotIn("linked.py", shown)
        self.assertNotIn("large.py", shown)

    def test_refresh_indexes_only_reviewed_selection_and_preview_token_is_one_time(
        self,
    ):
        tracked_file_count = self.index.status(str(self.repo))["file_count"]
        (self.repo / "choice_a.py").write_text(
            "def unselected_symbol(): return 1\n", encoding="utf-8"
        )
        (self.repo / "choice_b.py").write_text(
            "def selected_symbol(): return 2\n", encoding="utf-8"
        )
        first = self.preview(limit=1)
        second = self.preview(offset=1, limit=1, preview_token=first["preview_token"])
        self.assertEqual(self.index.symbol("selected_symbol"), [])
        result = self._refresh(["choice_b.py"], first["preview_token"])
        self.assertEqual(result["untracked_file_count"], 1)
        self.assertTrue(self.index.symbol("selected_symbol"))
        self.assertEqual(self.index.symbol("unselected_symbol"), [])
        before = self._index_snapshot()
        with self.assertRaisesRegex(ValueError, "already used|unavailable"):
            self._refresh(["choice_b.py"], first["preview_token"])
        self.assertEqual(self._index_snapshot(), before)
        self.assertEqual(second["eligible_paths"][0]["path"], "choice_b.py")
        self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        self.assertEqual(self.index.symbol("selected_symbol"), [])
        self.assertEqual(
            self.index.status(str(self.repo))["file_count"], tracked_file_count
        )

    def test_unreviewed_paths_and_changed_or_disappeared_files_fail_atomically(self):
        (self.repo / "choice_a.py").write_text(
            "def choice_a(): return 1\n", encoding="utf-8"
        )
        (self.repo / "choice_b.py").write_text(
            "def choice_b(): return 2\n", encoding="utf-8"
        )
        first = self.preview(limit=1)
        before = self._index_snapshot()
        with self.assertRaisesRegex(ValueError, "reviewed preview page"):
            self._refresh(["choice_b.py"], first["preview_token"])
        self.assertEqual(self._index_snapshot(), before)

        changed = self.preview()
        (self.repo / "choice_a.py").write_text(
            "def altered_choice(): return 3\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "changed"):
            self._refresh(["choice_a.py"], changed["preview_token"])
        self.assertEqual(self._index_snapshot(), before)

        disappeared = self.preview()
        (self.repo / "choice_a.py").unlink()
        with self.assertRaisesRegex(ValueError, "changed"):
            self._refresh(["choice_a.py"], disappeared["preview_token"])
        self.assertEqual(self._index_snapshot(), before)

    def test_file_disappearing_after_preview_revalidation_rolls_back_index_transaction(
        self,
    ):
        (self.repo / "candidate.py").write_text(
            "def candidate(): return 1\n", encoding="utf-8"
        )
        preview = self.preview()
        before = self._index_snapshot()
        original = self.index._read_source
        candidate_reads = 0

        def disappears(root, relative, **kwargs):
            nonlocal candidate_reads
            if relative == "candidate.py":
                candidate_reads += 1
                if candidate_reads == 2:
                    return None
            return original(root, relative, **kwargs)

        with patch.object(self.index, "_read_source", side_effect=disappears):
            with self.assertRaisesRegex(ValueError, "disappeared before read"):
                self._refresh(["candidate.py"], preview["preview_token"])
        self.assertGreaterEqual(candidate_reads, 2)
        self.assertEqual(self._index_snapshot(), before)

    def test_preview_token_is_scope_and_principal_bound_and_expires(self):
        (self.repo / "candidate.py").write_text(
            "def candidate(): pass\n", encoding="utf-8"
        )
        preview = self.preview()
        other_issued = self.service.security.provision(
            "agent-b", "deployment-b", "fixture", role="read-write"
        )
        other = self.service.security.authenticate(
            other_issued["token"], workspace="fixture"
        )
        with self.assertRaisesRegex(ValueError, "different principal or scope"):
            self._refresh(["candidate.py"], preview["preview_token"], other)
        session = self.index._untracked_previews[preview["preview_token"]]
        session["expires_at"] = 0
        with self.assertRaisesRegex(ValueError, "expired"):
            self._refresh(["candidate.py"], preview["preview_token"])
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.preview(preview_token="x" * 43)

        other_listener = Service(
            Store(self.db, namespace="untracked", workspace="fixture")
        )
        with self.assertRaisesRegex(ValueError, "unavailable"):
            other_listener.dispatch(
                "code_untracked_index",
                {
                    "repository": str(self.repo),
                    "untracked_paths": ["candidate.py"],
                    "preview_token": preview["preview_token"],
                },
                principal=self.principal,
            )

    def test_preview_cache_has_hard_per_principal_entry_bound(self):
        (self.repo / "candidate.py").write_text(
            "def candidate(): pass\n", encoding="utf-8"
        )
        tokens = [self.preview()["preview_token"] for _ in range(5)]
        binding = self.index._principal_binding(
            self.principal, self.service.store.namespace, self.service.store.workspace
        )
        owned = [
            item
            for item in self.index._untracked_previews.values()
            if item["binding"] == binding
        ]
        self.assertEqual(len(owned), self.index.MAX_UNTRACKED_PREVIEWS_PER_PRINCIPAL)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.preview(preview_token=tokens[0])

    def test_repository_revision_and_exclusion_policy_drift_invalidate_preview(self):
        (self.repo / "candidate.py").write_text(
            "def candidate(): pass\n", encoding="utf-8"
        )
        before = self._index_snapshot()
        revision_preview = self.preview()
        (self.repo / "committed.py").write_text(
            "def committed(): pass\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(self.repo), "add", "committed.py"], check=True)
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
                "move HEAD",
            ],
            check=True,
        )
        with self.assertRaisesRegex(ValueError, "changed"):
            self._refresh(["candidate.py"], revision_preview["preview_token"])
        self.assertEqual(self._index_snapshot(), before)

        policy_preview = self.preview()
        with patch("palimpsest.code_index._SECRET", re.compile(r"candidate\.py", re.I)):
            with self.assertRaisesRegex(ValueError, "changed"):
                self._refresh(["candidate.py"], policy_preview["preview_token"])
        self.assertEqual(self._index_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
