"""One AST per source on the actual transactional repository index path."""

import ast
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


class PythonParseReuseTests(unittest.TestCase):
    def test_index_builds_one_ast_per_python_file(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            repo.mkdir()
            source = (
                "from pkg import helper\n\ndef work(value):\n    return helper(value)\n"
            )
            (repo / "app.py").write_text(source)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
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
            store = Store(str(Path(directory) / "index.sqlite3"))
            index = CodeIndex(store)
            original = ast.parse
            parsed = []

            def parse(text, filename="<unknown>", *args, **kwargs):
                if filename == "app.py":
                    parsed.append(text)
                return original(text, filename, *args, **kwargs)

            with patch("palimpsest.code_index.ast.parse", side_effect=parse):
                result = index.index_repository(str(repo))
            self.assertEqual(result["files_indexed"], 1)
            with store.read_connection() as db:
                symbols = [
                    tuple(row)
                    for row in db.execute(
                        "SELECT name,kind FROM code_symbols ORDER BY name"
                    )
                ]
                edges = [
                    tuple(row)
                    for row in db.execute(
                        "SELECT target_name FROM code_edges ORDER BY target_name"
                    )
                ]
            self.assertIn(("work", "function"), symbols)
            self.assertIn(("pkg.helper",), edges)
            self.assertEqual(
                parsed,
                [source],
                "repository indexing must construct one AST per source",
            )

    def test_outcomes_and_direct_extraction_stay_equivalent(self):
        index = object.__new__(CodeIndex)
        for source, expected in (
            ("", "no_declarations"),
            ("x = 1\n", "no_declarations"),
            ("async def run(x):\n    return x\n", "declarations"),
            ("def broken(\n", "syntax_error"),
        ):
            with self.subTest(source=source):
                symbols, edges, outcome = index._extract_python_with_outcome(
                    source, "app.py"
                )
                self.assertEqual(outcome, expected)
                self.assertEqual(
                    (symbols, edges), index._extract_python(source, "app.py")
                )
