import unittest
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.affected_tests import classify_paths, select_affected_tests


class AffectedTestsTests(unittest.TestCase):
    def test_docs_only_keeps_full_suite_to_avoid_empty_success(self):
        decision = classify_paths(["README.md"])
        self.assertEqual(decision["mode"], "full")

    def test_test_only_selects_exact_changed_test_files(self):
        decision = classify_paths(["tests/test_alpha.py", "tests/test_beta.py"])
        self.assertEqual(decision["mode"], "subset")
        self.assertEqual(decision["tests"], ["tests.test_alpha", "tests.test_beta"])

    def test_deletion_or_unknown_path_forces_full(self):
        self.assertEqual(classify_paths(["D\ttests/test_alpha.py"])["mode"], "full")
        self.assertEqual(classify_paths(["src/unknown.py"])["mode"], "full")

    def test_real_runner_selects_discovered_module_from_git(self):
        runner = Path(__file__).resolve().parents[1] / "scripts/run_discovery.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests = root / "tests"
            tests.mkdir()
            (tests / "__init__.py").touch()
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()
            def commit(name):
                (tests / name).write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
                git("add", "tests")
                git("-c", "user.name=fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
                return git("rev-parse", "HEAD")
            git("init", "-q")
            base = commit("test_old.py")
            head = commit("test_new.py")
            report = root / "receipt.json"
            result = subprocess.run([sys.executable, str(runner), "--base-sha", base,
                                     "--head-sha", head, "--report", str(report)], cwd=root,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(report.read_text())
            self.assertEqual(receipt["discovered"], 2)
            self.assertEqual(receipt["executed_ids"], ["test_new.T.test_ok"])

    def test_shared_code_and_workflow_force_full(self):
        self.assertEqual(classify_paths(["src/palimpsest/store.py"])["mode"], "full")
        self.assertEqual(classify_paths([".github/workflows/pr.yml"])["mode"], "full")


if __name__ == "__main__":
    unittest.main()
