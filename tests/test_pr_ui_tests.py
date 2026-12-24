import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pr_ui_tests", ROOT / "scripts/pr_ui_tests.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class PRUITests(unittest.TestCase):
    def test_root_and_ui_invocations_resolve_same_repository(self):
        self.assertEqual(runner.repository_root(ROOT), ROOT)
        self.assertEqual(runner.repository_root(ROOT / "ui"), ROOT)

    def test_only_isolated_test_invocation_can_be_narrow(self):
        package = {"scripts": {"test": "node --test test-a.mjs && node test-b.cjs"}}
        self.assertEqual(runner.command_for_test("ui/test-a.mjs", package), ("node", "--test", "test-a.mjs"))
        self.assertEqual(runner.command_for_test("ui/test-b.cjs", package), ("node", "test-b.cjs"))
        self.assertIsNone(runner.command_for_test("ui/test-missing.mjs", package))

    def test_classification_falls_back_for_shared_unknown_and_manual(self):
        self.assertEqual(runner.choose(["ui/test-a.mjs"], {"scripts":{"test":"node --test test-a.mjs"}})[0][0], ("node", "--test", "test-a.mjs"))
        for paths in (["ui/src/app.js"], ["ui/test-a.mjs", "ui/test-b.cjs"], [], ["ui/test-a.mjs\tD"]):
            self.assertEqual(runner.choose(paths, {"scripts":{"test":"node --test test-a.mjs"}})[0][0], ("npm", "test"))

    def test_workflow_owns_the_separate_settings_gate(self):
        commands, _ = runner.choose(["ui/test-a.mjs"], {"scripts":{"test":"node --test test-a.mjs"}})
        self.assertEqual(commands, [("node", "--test", "test-a.mjs")])
        self.assertEqual((ROOT / '.github/workflows/local-ui.yml').read_text().count('- run: node test-settings.cjs'), 1)
        for invalid in ('npm exec test-a.mjs', 'node --require helper test-a.mjs'):
            self.assertIsNone(runner.command_for_test('ui/test-a.mjs', {'scripts': {'test': invalid}}))

    def test_real_git_diff_selects_changed_test_and_falls_back_on_deleted_file(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "ci@example.test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "CI"], cwd=repo, check=True)
            (repo / "ui").mkdir()
            (repo / "ui/test-a.mjs").write_text("base\n")
            (repo / "ui/package.json").write_text(json.dumps({"scripts":{"test":"node --test test-a.mjs"}}))
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            (repo / "ui/test-a.mjs").write_text("head\n")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "head"], cwd=repo, check=True)
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            self.assertEqual(runner.diff_paths(base, head, repo), ["M\tui/test-a.mjs"])
            self.assertEqual(runner.choose(runner.diff_paths(base, head, repo), json.loads((repo / "ui/package.json").read_text()))[0][0], ("node", "--test", "test-a.mjs"))
            self.assertEqual(runner.classify(["ui/test-a.mjs\tD"]), "full")


if __name__ == "__main__":
    unittest.main()
