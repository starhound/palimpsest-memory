import os, shutil, subprocess, tempfile, unittest
from palimpsest.code_index import CodeIndex
from palimpsest.store import Store

class CrossLanguageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo); subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
    def tearDown(self): shutil.rmtree(self.tmp)
    def snapshot(self, files):
        for name, text in files.items():
            path = os.path.join(self.repo, name); os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh: fh.write(text)
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "snapshot"], cwd=self.repo, check=True)
    def test_typescript_javascript_symbols_imports_and_test_edges(self):
        self.snapshot({"src/math.ts": "export function add(a: number, b: number) { return a + b; }\nexport class Calculator {}\n", "src/app.ts": "import { add } from './math';\nexport const run = () => add(1, 2);\n", "tests/app.test.ts": "import { run } from '../src/app';\ntest('run', () => run());\n"})
        idx = CodeIndex(Store(os.path.join(self.tmp, "db.sqlite3"))); result = idx.index_repository(self.repo)
        self.assertEqual(result["files_indexed"], 3)
        self.assertEqual(idx.symbol("add")[0]["kind"], "function")
        self.assertEqual(idx.symbol("Calculator")[0]["kind"], "class")
        self.assertTrue(any(x["kind"] == "import" for x in idx.references("add")))
        self.assertTrue(any(x["kind"] == "test" for x in idx.impact("run")["results"]))
        evidence = idx.evidence(name="add"); self.assertTrue(evidence["results"][0]["grounded"])
    def test_javascript_revision_change_invalidates_snippet(self):
        self.snapshot({"app.js": "export function greet(name) { return name; }\n"})
        idx = CodeIndex(Store(os.path.join(self.tmp, "db.sqlite3"))); first = idx.index_repository(self.repo)
        with open(os.path.join(self.repo, "app.js"), "a") as fh: fh.write("// changed\n")
        stale = idx.evidence(name="greet")["results"][0]
        self.assertFalse(stale["grounded"]); self.assertIsNone(stale["snippet"])
        self.assertEqual(idx.index_repository(self.repo)["files_indexed"], 1)
    def test_go_rust_symbols_are_supported_without_dependencies(self):
        self.snapshot({"main.go": "package main\nfunc main() {}\ntype Server struct {}\n", "lib.rs": "fn helper() {}\nstruct Config {}\n"})
        idx = CodeIndex(Store(os.path.join(self.tmp, "db.sqlite3"))); idx.index_repository(self.repo)
        self.assertTrue(idx.symbol("main")); self.assertTrue(idx.symbol("helper")); self.assertTrue(idx.symbol("Config"))
    def test_unsupported_and_malformed_files_are_safe(self):
        self.snapshot({"notes.txt": "function hidden() {}\n", "bad.ts": "export function broken( {", "image.bin": "\x00bad"})
        idx = CodeIndex(Store(os.path.join(self.tmp, "db.sqlite3"))); result = idx.index_repository(self.repo)
        self.assertEqual(result["files_indexed"], 2)
        self.assertEqual(idx.symbol("hidden"), []); self.assertEqual(idx.symbol("broken"), [])
        self.assertEqual(idx.status()["symbol_count"], 0)

if __name__ == "__main__": unittest.main()
