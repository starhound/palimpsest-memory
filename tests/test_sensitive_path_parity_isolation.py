"""Defensive parity guards for sensitive paths and local Git inventory isolation.

These tests pin two properties that were previously only implicit:

1. Any path the code index calls sensitive is also refused by connector
   refreshes and the local Git knowledge reader (one shared policy).
2. Every bounded local inventory (preview *and* ingest, tracked and untracked)
   runs Git with the isolated environment, so ambient GIT_DIR/GIT_WORK_TREE and
   user configuration cannot redirect what gets read.

No sensitive file content is ever included in assertions or in the index.
"""

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.code_index import CodeIndex, _exclusion_reason
from palimpsest.knowledge_connectors import _safe_repo_path
from palimpsest.knowledge_git import GitLimits, admitted_path
from palimpsest.store import Store

SENSITIVE_REASONS = {"secret_path", "sensitive_extension", "environment_file"}

# Every entry is categorized by the code index policy as sensitive.
SENSITIVE_PATHS = (
    ".env",
    ".env.local",
    "config/.env.production",
    "keys/private_key.pem",
    "src/secret_settings.py",
    "auth/credentials.json",
    "api/token.txt",
    "auth/password_reset.py",
    "etc/passwd",
    "tls/server.pem",
    "tls/client.key",
    "certs/app.p12",
    "certs/app.pfx",
    "deploy/.netrc",
    "deploy/.npmrc",
    "deploy/.pypirc",
    "deploy/.pgpass",
    "deploy/kubeconfig",
    ".kube/config",
    "ssh/id_ed25519",
)

ORDINARY_PATHS = (
    "app.py",
    "docs/setup.md",
    "pyproject.toml",
    ".github/workflows/ci.yml",
    "python.org.txt",
    "keys/readme.md",
)


class SensitivePathParityTests(unittest.TestCase):
    def test_code_index_marks_every_fixture_sensitive(self):
        for path in SENSITIVE_PATHS:
            with self.subTest(path=path):
                self.assertIn(_exclusion_reason(path), SENSITIVE_REASONS)

    def test_connector_refuses_every_code_index_sensitive_path(self):
        for path in SENSITIVE_PATHS:
            with self.subTest(path=path):
                self.assertFalse(
                    _safe_repo_path(path),
                    "connector admitted a path the code index excludes",
                )

    def test_local_git_reader_refuses_every_code_index_sensitive_path(self):
        for path in SENSITIVE_PATHS:
            with self.subTest(path=path):
                self.assertFalse(admitted_path(path, GitLimits()))

    def test_connector_still_refuses_existing_legacy_fragments(self):
        for path in (
            "deploy/id_rsa",
            "notes/secretary.txt",
            "docs/id_ed25519.pub",
            "cache/token-cache.bin",
            ".envrc",
        ):
            with self.subTest(path=path):
                self.assertFalse(_safe_repo_path(path))

    def test_ordinary_paths_remain_admitted_everywhere(self):
        for path in ORDINARY_PATHS:
            with self.subTest(path=path):
                self.assertTrue(_safe_repo_path(path))
                self.assertTrue(admitted_path(path, GitLimits()))

    def test_structural_traversal_guards_are_unchanged(self):
        for path in (
            "",
            "/etc/passwd",
            "a/../b.py",
            "a/./b.py",
            "a//b.py",
            "a\\b.py",
            "x" * 5000 + ".py",
            None,
            7,
        ):
            with self.subTest(path=path):
                self.assertFalse(_safe_repo_path(path))


class LocalGitInventoryIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        (self.repo / "app.py").write_text("def parity_marker():\n    return 1\n")
        self.git(self.repo, "add", ".")
        self.git(
            self.repo,
            "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "fixture",
        )
        self.index = CodeIndex(Store(self.base / "memory.sqlite3"))

    @staticmethod
    def git(root, *args):
        subprocess.run(
            ["git", "-C", str(root), *args],
            check=True,
            capture_output=True,
        )

    def test_ingest_tracked_inventory_requests_isolated_environment(self):
        seen = {}

        def observe(root, max_paths, max_bytes, timeout, *, isolated=False):
            seen.update(root=root, isolated=isolated)
            return ["app.py"]

        with patch("palimpsest.git_inventory.tracked_paths", observe):
            self.index._tracked_inventory(str(self.repo))
        self.assertEqual(seen["isolated"], True)

    def test_untracked_inventory_requests_isolated_environment(self):
        seen = {}

        def observe(root, max_paths, max_bytes, timeout, *, isolated=False):
            seen.update(isolated=isolated)
            return []

        with patch("palimpsest.git_inventory.untracked_paths", observe):
            self.index._untracked_inventory(
                str(self.repo), deadline=time.monotonic() + 10
            )
        self.assertEqual(seen["isolated"], True)

    def test_ambient_git_dir_cannot_redirect_local_ingest(self):
        decoy = self.base / "decoy"
        decoy.mkdir()
        self.git(decoy, "init", "-q")
        (decoy / "decoy_only.py").write_text("def decoy_marker():\n    return 0\n")
        self.git(decoy, "add", ".")
        self.git(
            decoy,
            "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "decoy",
        )
        with patch.dict(
            os.environ,
            {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy)},
        ):
            result = self.index.index_repository(str(self.repo))
        self.assertEqual(result["files_indexed"], 1)
        self.assertTrue(self.index.symbol("parity_marker"))
        self.assertFalse(self.index.symbol("decoy_marker"))


if __name__ == "__main__":
    unittest.main()