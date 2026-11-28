import os
import shutil
import subprocess
import tempfile
import unittest
from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from palimpsest.store import Store

class CodeIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo)
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.db = os.path.join(self.tmp, "memory.sqlite3")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def commit(self, files):
        for name, text in files.items():
            path = os.path.join(self.repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(text)
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "snapshot"], cwd=self.repo, check=True)

    def test_snapshot_extracts_python_and_supports_queries(self):
        self.commit({"app.py": "import os\n\ndef greet(name):\n    return os.path.join(name)\n"})
        index = CodeIndex(Store(self.db))
        result = index.index_repository(self.repo)
        self.assertEqual(result["files_indexed"], 1)
        self.assertEqual(index.search("join", 10)[0]["path"], "app.py")
        symbols = index.symbol("greet")
        self.assertTrue(any(row["kind"] == "function" for row in symbols))
        self.assertTrue(index.references("greet"))

    def test_scan_excludes_unsafe_and_incremental_files(self):
        with open(os.path.join(self.repo, ".gitignore"), "w") as fh:
            fh.write("ignored.py\n")
        self.commit({"main.py": "def stable():\n    return 1\n", "ignored.py": "def hidden():\n    return 2\n", "vendor/lib.py": "def vendored():\n    return 3\n", "config.secret": "TOKEN=secret\n"})
        index = CodeIndex(Store(self.db))
        first = index.index_repository(self.repo)
        second = index.index_repository(self.repo)
        self.assertEqual(first["files_indexed"], 2)
        self.assertEqual(second["files_indexed"], 0)
        self.assertEqual(second["files_skipped"], 2)
        self.assertEqual(index.symbol("hidden"), [])
        self.assertEqual(index.symbol("vendored"), [])
        self.assertEqual(index.symbol("stable")[0]["path"], "main.py")

    def test_changed_file_reindexes_without_sqlite_parameter_error(self):
        self.commit({"app.py": "def stable():\n    return 1\n"})
        index = CodeIndex(Store(self.db))
        first = index.index_repository(self.repo)
        self.assertEqual(first["files_indexed"], 1)
        path = os.path.join(self.repo, "app.py")
        with open(path, "w") as fh:
            fh.write("def stable():\n    return 2\n\ndef changed():\n    return stable()\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "changed"], cwd=self.repo, check=True)
        second = index.index_repository(self.repo)
        self.assertEqual(second["files_indexed"], 1)
        self.assertTrue(index.symbol("changed"))

    def test_graph_and_impact_include_directed_callers(self):
        self.commit({"a.py": "def leaf():\n    return 1\n", "b.py": "from a import leaf\n\ndef caller():\n    return leaf()\n"})
        index = CodeIndex(Store(self.db))
        index.index_repository(self.repo)
        refs = index.references("leaf")
        self.assertTrue(any(r["kind"] == "call" for r in refs))
        self.assertTrue(index.impact("leaf"))

    def test_service_dispatches_code_operations(self):
        self.commit({"app.py": "def hello():\n    return 1\n"})
        service = Service(Store(self.db))
        result = service.dispatch("code_index_repository", {"path": self.repo})
        self.assertEqual(result["files_indexed"], 1)
        self.assertEqual(service.dispatch("code_index_status", {"path": self.repo})["file_count"], 1)
        self.assertTrue(service.dispatch("code_search", {"query": "hello"})["results"])

    def test_evidence_is_grounded_and_marks_working_tree_stale(self):
        self.commit({"app.py": "def greet(name):\n    return name\n"})
        index = CodeIndex(Store(self.db))
        indexed = index.index_repository(self.repo)
        evidence = index.evidence(name="greet", limit=5)
        self.assertEqual(evidence["indexed_revision"], indexed["revision"])
        self.assertTrue(evidence["results"][0]["grounded"])
        self.assertEqual(evidence["results"][0]["repository_path"], os.path.realpath(self.repo))
        self.assertEqual(evidence["results"][0]["file_path"], "app.py")
        with open(os.path.join(self.repo, "app.py"), "a") as fh:
            fh.write("\n# changed\n")
        stale = index.evidence(name="greet", limit=5)["results"][0]
        self.assertFalse(stale["grounded"])
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["snippet"])

    def test_review_context_reports_changed_files_dependents_tests_and_bad_base(self):
        self.commit({"app.py": "def leaf():\n    return 1\n", "test_app.py": "from app import leaf\n"})
        index = CodeIndex(Store(self.db))
        index.index_repository(self.repo)
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.commit({"app.py": "def leaf():\n    return 2\n\ndef caller():\n    return leaf()\n"})
        context = index.review_context(base_revision=base, limit=10)
        self.assertEqual(context["base_revision"], base)
        self.assertIn("app.py", context["changed_files"])
        self.assertIn("test_app.py", context["likely_test_files"])
        self.assertTrue(context["impacted_symbols"])
        self.assertIn("limitations", context)
        error = index.review_context(base_revision="does-not-exist", limit=10)
        self.assertEqual(error["error"]["code"], "invalid_base_revision")

    def test_service_exposes_evidence_and_review_context(self):
        self.commit({"app.py": "def hello():\n    return 1\n"})
        service = Service(Store(self.db))
        service.dispatch("code_index_repository", {"path": self.repo})
        self.assertTrue(service.dispatch("code_evidence", {"name": "hello"})["results"])
        self.commit({"app.py": "def hello():\n    return 2\n"})
        self.assertIn("changed_files", service.dispatch("code_review_context", {"limit": 5}))

    def test_evidence_query_mode_returns_grounded_results_with_edge_field(self):
        self.commit({"app.py": "from fastapi import FastAPI\n\napp = FastAPI()\n"})
        index = CodeIndex(Store(self.db))
        indexed = index.index_repository(self.repo)
        evidence = index.evidence(query="FastAPI API", limit=5)
        self.assertTrue(evidence["results"])
        result = evidence["results"][0]
        self.assertTrue(result["grounded"])
        self.assertIn("edge", result)
        self.assertIsNone(result["edge"])
        self.assertEqual(evidence["indexed_revision"], indexed["revision"])

if __name__ == "__main__":
    unittest.main()
