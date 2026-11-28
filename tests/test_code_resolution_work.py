"""Resolution preserves evidence while avoiding per-test full-table scans."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


class ResolutionWorkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        files = {
            "app.py": "def leaf():\n    return 1\nclass First:\n    def leaf(self):\n        return 2\nclass Second:\n    def leaf(self):\n        return 3\n",
            "other.py": "def duplicate():\n    return 2\n",
            "third.py": "def duplicate():\n    return 3\n",
            "tests/test_alias.py": "from app import leaf as selected\ndef test_alias():\n    return selected()\n",
            "tests/test_ambiguous.py": "duplicate()\n",
            "test_second.py": "from app import leaf\nleaf()\n",
            "config.json": '{"qualified": "app.leaf", "partial": "prefix.leafSuffix", "bare": "duplicate"}',
        }
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3")
        self.index = CodeIndex(self.store)
        self.index.index_repository(str(self.root))

    def test_resolver_reads_edges_once_not_once_per_test_file(self):
        statements = []
        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
            before = [
                tuple(r)
                for r in db.execute(
                    "SELECT target_name,kind,file_id,line,resolved_symbol_id,resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )
            ]
            db.set_trace_callback(statements.append)
            try:
                self.index._resolve_edges(db, rid)
            finally:
                db.set_trace_callback(None)
            after = [
                tuple(r)
                for r in db.execute(
                    "SELECT target_name,kind,file_id,line,resolved_symbol_id,resolution,precision FROM code_edges ORDER BY file_id,line,target_name,kind"
                )
            ]
            self.assertEqual(after, before)
            alias = db.execute(
                "SELECT e.resolution,s.name FROM code_edges e JOIN code_files f ON f.id=e.file_id LEFT JOIN code_symbols s ON s.id=e.resolved_symbol_id WHERE f.path='tests/test_alias.py' AND e.target_name='app.leaf'"
            ).fetchall()
            self.assertTrue(alias)
            self.assertTrue(all(tuple(row) == ("resolved", "leaf") for row in alias))
            ambiguous = db.execute(
                "SELECT e.resolution FROM code_edges e JOIN code_files f ON f.id=e.file_id WHERE f.path='tests/test_ambiguous.py' AND e.target_name='duplicate'"
            ).fetchall()
            self.assertTrue(ambiguous)
            self.assertTrue(all(row[0] == "unresolved" for row in ambiguous))
        reads = [
            sql
            for sql in statements
            if sql.lstrip().upper().startswith("SELECT") and "FROM code_edges" in sql
        ]
        self.assertEqual(len(reads), 1, reads)

    def test_configuration_reuses_literal_probes_without_changing_substring_edges(self):
        from collections import Counter
        from unittest.mock import patch

        probes = Counter()

        class ObservedText(str):
            def __contains__(self, literal):
                probes[literal] += 1
                return super().__contains__(literal)

        with self.store.unit_of_work() as db:
            rid = db.execute("SELECT id FROM code_repositories").fetchone()[0]
            with patch.object(
                self.index,
                "_safe_text",
                side_effect=lambda data: ObservedText(data.decode()),
            ):
                self.index._resolve_edges(db, rid)
            rows = db.execute(
                "SELECT e.target_name,s.name FROM code_edges e JOIN code_files f ON f.id=e.file_id LEFT JOIN code_symbols s ON s.id=e.resolved_symbol_id WHERE e.kind='configuration' ORDER BY e.id"
            ).fetchall()
            # Preserve current literal substring matching, including a suffix.
            # The bare leaf key has three distinct definitions: abstain for
            # that key, retaining the two uniquely qualified structural hints.
            self.assertEqual([tuple(row) for row in rows], [("leaf", "leaf")] * 2)
            self.assertEqual(probes[".leaf"], 1)

    def test_conflicting_import_aliases_do_not_certify_calls_before_rebinding(self):
        files = {
            "first.py": "def unique():\n    return 1\n",
            "second.py": "def unique():\n    return 2\n",
            "caller.py": "import first as chosen\nchosen.unique()\nimport second as chosen\nchosen.unique()\n",
            "from_caller.py": "from first import unique as selected\nselected()\nfrom second import unique as selected\nselected()\n",
        }
        for name, text in files.items():
            (self.root / name).write_text(text)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.index.index_repository(str(self.root))
        with self.store.unit_of_work() as db:
            for path, target in (("caller.py", "chosen.unique"), ("from_caller.py", "selected")):
                rows = db.execute(
                    "SELECT DISTINCT e.target_name,e.kind,e.resolution,e.resolved_symbol_id,e.line "
                    "FROM code_edges e JOIN code_files f ON f.id=e.file_id "
                    "WHERE f.path=? AND e.line IN (2,4) AND e.target_name=? ORDER BY e.line",
                    (path, target),
                ).fetchall()
                self.assertEqual([tuple(row) for row in rows], [
                    (target, "unresolved", "unresolved", None, 2),
                    (target, "unresolved", "unresolved", None, 4),
                ])

    def test_conflicting_aliases_in_one_import_statement_abstain(self):
        for name in ("first", "second"):
            (self.root / f"{name}.py").write_text("def unique():\n    return 1\n")
        (self.root / "caller.py").write_text(
            "import first as chosen, second as chosen\nchosen.unique()\n"
        )
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.index.index_repository(str(self.root))
        with self.store.unit_of_work() as db:
            rows = db.execute(
                "SELECT e.target_name,e.resolution,e.resolved_symbol_id FROM code_edges e "
                "JOIN code_files f ON f.id=e.file_id WHERE f.path='caller.py' AND e.line=2"
            ).fetchall()
            self.assertIn(("chosen.unique", "unresolved", None), [tuple(row) for row in rows])
            self.assertTrue(all(row[1] == "unresolved" for row in rows))

    def test_alias_resolution_is_scoped_and_missing_or_star_imports_abstain(self):
        files = {
            "targets.py": "def unique():\n    return 1\n",
            "caller_import_as.py": "import targets as target_pkg\ndef run():\n    target_pkg.unique()\n",
            "caller_from_as.py": "from targets import unique as selected\ndef run():\n    selected()\n",
            "caller_shadow.py": "import targets as target_pkg\ndef run(target_pkg):\n    target_pkg.unique()\n",
            "caller_lambda.py": "import targets as target_pkg\ndef run():\n    shadowed = lambda target_pkg: target_pkg.unique()\n    safe = lambda value: target_pkg.unique()\n    return shadowed, safe\n",
            "caller_unrelated_shadow.py": "import targets as target_pkg\ndef safe():\n    target_pkg.unique()\ndef shadow(target_pkg):\n    target_pkg.unique()\n",
            "caller_nested_alias.py": "def outer():\n    import targets as target_pkg\n    def inner():\n        target_pkg.unique()\n    return inner()\n",
            "caller_star.py": "from targets import *\ndef run():\n    unique()\n",
            "caller_missing.py": "from missing_package import unique\ndef run():\n    unique()\n",
            "caller_conditional.py": "def run(flag):\n    if flag:\n        from missing_package import unique\n    unique()\n",
            "pkg/__init__.py": "",
            "pkg/targets.py": "def relative_unique():\n    return 1\n",
            "pkg/caller_relative.py": "from .targets import relative_unique as selected\ndef run():\n    selected()\n",
        }
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(["git", "-C", str(self.root), "add", "."], check=True)
        self.index.index_repository(str(self.root))

        def edges(path):
            with self.store.unit_of_work() as db:
                return [tuple(row) for row in db.execute(
                    "SELECT e.target_name,e.kind,e.resolution,s.qualified_name FROM code_edges e "
                    "JOIN code_files f ON f.id=e.file_id LEFT JOIN code_symbols s ON s.id=e.resolved_symbol_id "
                    "WHERE f.path=? ORDER BY e.line,e.id", (path,))]

        import_as = edges("caller_import_as.py")
        self.assertTrue(any(target == "targets.unique" and kind == "call" and resolution == "resolved"
                            and resolved == "unique" for target, kind, resolution, resolved in import_as))
        with self.store.unit_of_work() as db:
            alias_span = db.execute(
                "SELECT f.path,e.line FROM code_edges e JOIN code_files f ON f.id=e.file_id "
                "WHERE f.path='caller_import_as.py' AND e.target_name='targets.unique' AND e.kind='call' LIMIT 1"
            ).fetchone()
            self.assertEqual(tuple(alias_span), ('caller_import_as.py', 3))
        from_as = edges("caller_from_as.py")
        self.assertTrue(any(target == "targets.unique" and kind == "call" and resolution == "resolved"
                            and resolved == "unique" for target, kind, resolution, resolved in from_as))
        shadowed = edges("caller_shadow.py")
        self.assertTrue(any(target == "target_pkg.unique" and resolution == "unresolved"
                            for target, _, resolution, _ in shadowed))
        lambda_edges = edges("caller_lambda.py")
        self.assertTrue(any(target == "target_pkg.unique" and kind == "unresolved"
                            and resolution == "unresolved" for target, kind, resolution, _ in lambda_edges))
        self.assertTrue(any(target == "targets.unique" and kind == "call"
                            and resolution == "resolved" for target, kind, resolution, _ in lambda_edges))
        star = edges("caller_star.py")
        self.assertTrue(any(target == "unique" and kind == "unresolved" and resolution == "unresolved"
                            for target, kind, resolution, _ in star))
        missing = edges("caller_missing.py")
        self.assertTrue(any(target == "missing_package.unique" and kind == "unresolved"
                            and resolution == "unresolved" for target, kind, resolution, _ in missing))
        conditional = edges("caller_conditional.py")
        self.assertTrue(any(target == "unique" and kind == "unresolved" and resolution == "unresolved"
                            for target, kind, resolution, _ in conditional))
        unrelated = edges("caller_unrelated_shadow.py")
        self.assertTrue(any(target == "targets.unique" and resolution == "resolved"
                            for target, _, resolution, _ in unrelated))
        self.assertTrue(any(target == "target_pkg.unique" and kind == "unresolved"
                            and resolution == "unresolved" for target, kind, resolution, _ in unrelated))
        nested = edges("caller_nested_alias.py")
        self.assertTrue(any(target == "targets.unique" and kind == "call" and resolution == "resolved"
                            for target, kind, resolution, _ in nested))
        relative = edges("pkg/caller_relative.py")
        self.assertTrue(any(target == "pkg.targets.relative_unique" and kind == "call"
                            and resolution == "resolved" and resolved == "relative_unique"
                            for target, kind, resolution, resolved in relative))


if __name__ == "__main__":
    unittest.main()
