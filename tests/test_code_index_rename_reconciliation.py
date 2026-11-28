"""Tracked renames replace paths atomically while preserving old citations."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from palimpsest.code_index import CodeIndex
from palimpsest.store import Store


class CodeIndexRenameReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.old = self.repo / "app.py"
        self.old.write_text("def retained_symbol(): return 1\n", encoding="utf-8")
        self._commit("initial")
        self.index = CodeIndex(Store(self.root / "index.sqlite3"))
        self.index.index_repository(str(self.repo))
        with self.index._conn() as db:
            repo_id = db.execute(
                "SELECT id FROM code_repositories WHERE path=?", (str(self.repo),)
            ).fetchone()[0]
            file_row = db.execute(
                "SELECT id,hash,revision FROM code_files WHERE repository_id=? AND path='app.py'",
                (repo_id,),
            ).fetchone()
            db.execute(
                """INSERT INTO code_memory_links(namespace,workspace,memory_id,repository_id,
                file_id,path,line,revision,content_hash,relation,agent,deployment,status)
                VALUES(?,?,?,?,?,?,?,?,?,'supports','test','test','grounded')""",
                (
                    self.index.store.namespace,
                    self.index.store.workspace,
                    "historical-memory",
                    repo_id,
                    file_row["id"],
                    "app.py",
                    1,
                    file_row["revision"],
                    file_row["hash"],
                ),
            )

    def _commit(self, message):
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                message,
            ],
            check=True,
        )

    def _assert_rename(self, destination, contents):
        with self.index._conn(write=False) as db:
            before_link = dict(
                db.execute(
                    "SELECT * FROM code_memory_links WHERE memory_id='historical-memory'"
                ).fetchone()
            )
        target = self.repo / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        self.old.rename(target)
        (self.repo / destination).write_text(contents, encoding="utf-8")
        self._commit("rename")
        result = self.index.index_repository(str(self.repo))
        self.assertEqual(result["file_count"], 1)
        with self.index._conn(write=False) as db:
            paths = [
                row[0]
                for row in db.execute(
                    "SELECT path FROM code_files WHERE repository_id=(SELECT id FROM code_repositories WHERE path=?)",
                    (str(self.repo),),
                )
            ]
            after_link = dict(
                db.execute(
                    "SELECT * FROM code_memory_links WHERE memory_id='historical-memory'"
                ).fetchone()
            )
            symbols = [
                row[0]
                for row in db.execute(
                    "SELECT s.name FROM code_symbols s JOIN code_files f ON f.id=s.file_id WHERE f.path=?",
                    (destination,),
                )
            ]
        self.assertEqual(paths, [destination])
        expected = (
            "retained_symbol" if "retained_symbol" in contents else "replacement_symbol"
        )
        self.assertIn(expected, symbols)
        self.assertNotIn(
            "retained_symbol"
            if expected == "replacement_symbol"
            else "replacement_symbol",
            symbols,
        )
        for field in ("path", "line", "revision", "content_hash", "file_id"):
            self.assertEqual(after_link[field], before_link[field])
        self.assertEqual(after_link["status"], "invalidated")
        self.assertEqual(after_link["invalidation_reason"], "file_removed")

    def test_identical_content_rename_adds_new_path_and_keeps_old_citation(self):
        self._assert_rename("src/renamed.py", "def retained_symbol(): return 1\n")

    def test_changed_content_rename_replaces_symbols_without_rewriting_citation(self):
        self._assert_rename("src/replaced.py", "def replacement_symbol(): return 2\n")


if __name__ == "__main__":
    unittest.main()
