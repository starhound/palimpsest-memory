import unittest
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from scripts.affected_tests import classify_paths, select_affected_tests


class AffectedTestsTests(unittest.TestCase):
    def test_docs_only_selects_documentation_sentinel(self):
        decision = classify_paths(["README.md"])
        self.assertEqual(decision["mode"], "subset")
        self.assertEqual(decision["tests"], ["tests.test_docs_reference"])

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

    def test_source_reverse_import_selects_transitive_tests(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = {
                "palimpsest/__init__.py": "_DOMAIN_MODULES = {'legacy_leaf': 'domains.repositories.leaf'}",
                "palimpsest/domains/repositories/leaf.py": "VALUE = 1\n",
                "palimpsest/bridge.py": "from palimpsest.legacy_leaf import VALUE\n",
                "tests/__init__.py": "",
                "tests/test_direct.py": "from palimpsest.legacy_leaf import VALUE\n",
                "tests/test_transitive.py": "from palimpsest.bridge import VALUE\n",
                "tests/test_unrelated.py": "import unittest\n",
            }
            for name, text in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True).strip()
            git("init", "-q")
            git("add", ".")
            git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (root / "palimpsest/domains/repositories/leaf.py").write_text("VALUE = 2\n")
            git("add", ".")
            git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "change")
            head = git("rev-parse", "HEAD")
            decision = select_affected_tests(base, head, cwd=root)
            self.assertEqual(decision["tests"], ["tests.test_direct", "tests.test_transitive"])

    def test_docs_sentinel(self):
        self.assertEqual(classify_paths(["docs/guide.md"])["tests"], ["tests.test_docs_reference"])

    def test_shared_code_and_workflow_force_full(self):
        self.assertEqual(classify_paths(["src/palimpsest/store.py"])["mode"], "full")
        self.assertEqual(classify_paths([".github/workflows/pr.yml"])["mode"], "full")


if __name__ == "__main__":
    unittest.main()
