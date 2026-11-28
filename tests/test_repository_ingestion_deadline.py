"""Repository indexing observes one deadline and never publishes partial rows."""
import subprocess
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from palimpsest.store import Store


class RepositoryIngestionDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.commit("def original():\n    return 1\n")
        self.store = Store(Path(self.tmp.name) / "memory.sqlite3")
        self.service = Service(self.store)
        self.index = self.service.code_index

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()

    def commit(self, text):
        (self.repo / "app.py").write_text(text)
        self.git("add", "app.py")
        self.git(
            "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
            "commit", "-qm", "snapshot",
        )

    def snapshot(self):
        with self.store.read_connection() as db:
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'code_%' ORDER BY name"
            )]
            return {
                table: [tuple(row) for row in db.execute(
                    'SELECT * FROM "' + table + '" ORDER BY rowid'
                )]
                for table in tables
            }

    def test_parser_boundary_expiration_rolls_back_service_refresh(self):
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        self.commit("def candidate():\n    return 2\n")
        extract = CodeIndex._extract_python

        def slow_extract(index, text, path):
            time.sleep(0.08)
            return extract(index, text, path)

        with patch.object(CodeIndex, "INGESTION_TIMEOUT", 0.04, create=True), patch.object(
            CodeIndex, "_extract_python", slow_extract
        ):
            with self.assertRaisesRegex(
                ValueError, "repository ingestion deadline exceeded"
            ) as raised:
                self.service.dispatch("code_index_repository", {"path": str(self.repo)})

        self.assertEqual(raised.exception.code, "repository_ingestion_deadline_exceeded")
        self.assertEqual(raised.exception.status, 408)
        self.assertEqual(raised.exception.phase, "parser")
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.index.symbol("original"))
        self.assertEqual(self.index.symbol("candidate"), [])

    def assert_deadline_rolls_back(self, phase, delayed_operation, timeout=0.04):
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        self.commit("def candidate():\n    return 2\n")
        with patch.object(CodeIndex, "INGESTION_TIMEOUT", timeout, create=True), delayed_operation:
            with self.assertRaises(ValueError) as raised:
                self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        self.assertEqual(raised.exception.code, "repository_ingestion_deadline_exceeded")
        self.assertEqual(raised.exception.status, 408)
        self.assertEqual(raised.exception.phase, phase)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.index.symbol("original"))
        self.assertEqual(self.index.symbol("candidate"), [])

    def test_initial_git_call_uses_shared_budget(self):
        original = CodeIndex._git

        def slow_git(index, path, *args, **kwargs):
            time.sleep(0.08)
            return original(index, path, *args, **kwargs)

        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        self.commit("def candidate():\n    return 2\n")
        with patch.object(CodeIndex, "INGESTION_TIMEOUT", 0.04, create=True), patch.object(
            CodeIndex, "_git", slow_git
        ):
            with self.assertRaises(ValueError) as raised:
                self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        self.assertEqual(raised.exception.code, "repository_ingestion_deadline_exceeded")
        self.assertEqual(raised.exception.phase, "git")
        self.assertEqual(self.snapshot(), before)

    def test_inventory_boundary_uses_shared_budget(self):
        from palimpsest import git_inventory

        tracked_paths = git_inventory.tracked_paths

        def slow_inventory(*args, **kwargs):
            time.sleep(0.08)
            return tracked_paths(*args, **kwargs)

        self.assert_deadline_rolls_back(
            "inventory", patch.object(git_inventory, "tracked_paths", slow_inventory)
        )

    def test_database_phase_expiration_rolls_back_after_graph_writes(self):
        from palimpsest import coding_search

        refresh = coding_search.refresh_documents

        def slow_refresh(index, db, rid, **kwargs):
            refresh(index, db, rid, **kwargs)
            time.sleep(0.08)

        self.assert_deadline_rolls_back(
            "sql_or_validation",
            patch.object(coding_search, "refresh_documents", slow_refresh),
        )

    def test_sqlite_vm_deadline_interrupts_and_rolls_back(self):
        resolve = CodeIndex._resolve_edges

        def expensive_sql(index, db, rid, budget=None):
            resolve(index, db, rid, budget=budget)
            budget.check("sql_or_validation")
            db.execute(
                "WITH RECURSIVE counter(value) AS (VALUES(0) UNION ALL "
                "SELECT value + 1 FROM counter WHERE value < 100000000) "
                "SELECT max(value) FROM counter"
            ).fetchone()

        self.assert_deadline_rolls_back(
            "sql_or_validation",
            patch.object(CodeIndex, "_resolve_edges", expensive_sql),
            timeout=0.2,
        )

    def test_commit_lock_wait_is_bounded_and_snapshot_is_preserved(self):
        from palimpsest import coding_search

        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        self.commit("def candidate():\n    return 2\n")
        refresh = coding_search.refresh_documents
        held = {}

        def hold_reader_after_index_writes(index, db, rid, **kwargs):
            result = refresh(index, db, rid, **kwargs)
            reader = sqlite3.connect(
                self.store._path, timeout=2, check_same_thread=False
            )
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM code_repositories").fetchone()
            held["reader"] = reader
            held["release"] = threading.Thread(
                target=lambda: (time.sleep(0.8), reader.commit()), daemon=True
            )
            held["release"].start()
            return result

        start = time.monotonic()
        with (
            patch.object(CodeIndex, "INGESTION_TIMEOUT", 0.3, create=True),
            patch.object(coding_search, "refresh_documents", hold_reader_after_index_writes),
        ):
            with self.assertRaises(ValueError) as raised:
                self.index.index_repository(str(self.repo))
        elapsed = time.monotonic() - start
        held["release"].join(timeout=2)
        held["reader"].close()

        self.assertFalse(held["release"].is_alive())
        self.assertEqual(raised.exception.code, "repository_ingestion_deadline_exceeded")
        self.assertEqual(raised.exception.status, 408)
        self.assertEqual(raised.exception.phase, "sql_or_validation")
        self.assertLess(elapsed, 0.6, f"commit lock wait escaped the deadline: {elapsed:.3f}s")
        self.assertEqual(self.snapshot(), before)

    def test_service_refresh_shares_budget_with_repository_preflight(self):
        self.service.dispatch("code_index_repository", {"path": str(self.repo)})
        before = self.snapshot()
        self.commit("def candidate():\n    return 2\n")
        reader = sqlite3.connect(self.store._path, timeout=2, check_same_thread=False)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM code_repositories").fetchone()
        release = threading.Thread(
            target=lambda: (time.sleep(0.4), reader.commit()), daemon=True
        )
        release.start()
        start = time.monotonic()
        with patch.object(CodeIndex, "INGESTION_TIMEOUT", 0.08, create=True):
            with self.assertRaises(ValueError) as raised:
                self.service.dispatch("code_refresh", {"repository": str(self.repo)})
        elapsed = time.monotonic() - start
        release.join(timeout=2)

        self.assertFalse(release.is_alive())
        self.assertEqual(raised.exception.code, "repository_ingestion_deadline_exceeded")
        self.assertEqual(raised.exception.status, 408)
        self.assertEqual(raised.exception.phase, "sql_or_validation")
        self.assertLess(elapsed, 0.7, f"Service refresh restarted its budget: {elapsed:.3f}s")
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.index.symbol("original"))

    def test_small_repository_indexes_with_default_budget(self):
        result = self.service.dispatch(
            "code_index_repository", {"path": str(self.repo)}
        )
        self.assertEqual(result["file_count"], 1)
        self.assertTrue(self.index.symbol("original"))


if __name__ == "__main__":
    unittest.main()
