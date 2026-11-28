"""Privacy audit covers older branches and metadata without printing matches."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.check_public_source import audit


class PublicSourceAuditTests(unittest.TestCase):
    def test_history_checks_old_blob_author_and_tag(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", directory, *args], stderr=subprocess.DEVNULL
                )

            git("init", "--initial-branch=main")
            git("config", "user.name", "Synthetic Contributor")
            git("config", "user.email", "person@sensitive.example.invalid")
            (root / "sample.txt").write_text("synthetic-private-value")
            git("add", ".")
            git("commit", "-m", "Initial synthetic fixture")
            git("branch", "synthetic-private-branch")
            git("tag", "-a", "fixture", "-m", "synthetic-private-tag-message")
            git("config", "user.email", "public@example.invalid")
            (root / "sample.txt").write_text("public replacement")
            git("commit", "-am", "Replace fixture")
            rules = {"value": "synthetic-private", "contact": "sensitive[.]example"}
            self.assertTrue(audit(root, rules)["passed"])
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                result = audit(root, rules, history=True)
            self.assertEqual(output.getvalue(), "")
            self.assertFalse(result["passed"])
            self.assertEqual(
                {x["kind"] for x in result["findings"]},
                {"ref", "blob", "commit", "tag"},
            )
            serialized = json.dumps(result)
            self.assertNotIn("person@sensitive.example.invalid", serialized)
            self.assertNotIn("synthetic-private-value", serialized)
            self.assertNotIn("synthetic-private-tag-message", serialized)

    def test_binary_and_untracked_files_are_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", directory], check=True, capture_output=True)
            (root / "fixture.bin").write_bytes(b"\0synthetic-private-value")
            result = audit(root, {"private": "synthetic-private"})
            self.assertFalse(result["passed"])
            self.assertEqual(result["binary_objects"], 1)
            self.assertEqual(result["findings"][0]["location"], "fixture.bin")
