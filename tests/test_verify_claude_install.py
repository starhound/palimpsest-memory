import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import build_claude_code_plugin as builder


class ClaudeInstallTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "installed"
        builder.build(self.root)
        self.row = dict(
            id="palimpsest@palimpsest",
            enabled=True,
            scope="user",
            version=builder.project_version(),
            installPath=str(self.root),
        )

    def verify(self, rows, *, ok=False, args=()):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.verify_claude_install", *args],
            cwd=builder.ROOT,
            text=True,
            input=json.dumps(rows),
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        if ok:
            return json.loads(result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(str(self.home), result.stderr)
        self.assertIn("verification failed", result.stderr)

    def test_exact_cache_and_missing_skill(self):
        report = self.verify([self.row], ok=True)
        self.assertEqual(report["version"], builder.project_version())
        self.assertEqual(report["skill"], "palimpsest-memory")
        (self.root / "skills/palimpsest-memory/SKILL.md").unlink()
        self.verify([self.row])

    def test_folder_is_not_a_release_cache_or_a_fallback(self):
        row = dict(
            self.row,
            readFromFolder=str(self.home / "missing"),
            folderVersion=self.row["version"],
        )
        args = ("--local-marketplace", "example")
        row["id"] = "palimpsest@example"
        self.verify([row], args=args)
        row["readFromFolder"] = str(self.root)
        self.assertEqual(
            self.verify([row], ok=True, args=args)["source"], "local-folder"
        )
        row["id"] = self.row["id"]
        self.verify([row])

    def test_only_one_enabled_user_registration(self):
        for rows in (
            [],
            [self.row, self.row],
            [dict(self.row, enabled=False)],
            [dict(self.row, enabled=1)],
            [dict(self.row, scope="project")],
            [dict(self.row, version="0.23.0-invalid")],
            [dict(self.row, installPath=".")],
        ):
            with self.subTest(rows=rows):
                self.verify(rows)

    def test_reject_extra_hook_and_changed_skill_without_repair(self):
        hook = self.root / "hooks.json"
        hook.write_text("{}")
        self.verify([self.row])
        hook.unlink()
        skill = self.root / "skills/palimpsest-memory/SKILL.md"
        skill.write_text("changed")
        self.verify([self.row])
        self.assertEqual(skill.read_text(), "changed")

    def test_linked_plugin_is_not_an_owned_copy(self):
        alias = self.home / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.verify([dict(self.row, installPath=str(alias))])
