"""Real SQLite handles owned by the executable crash-recovery evaluation."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evaluation import code_index_crash_recovery as experiment
from palimpsest.store import Store
from palimpsest.code_index import CodeIndex


class SQLiteProbeCustodyTests(unittest.TestCase):
    def observe(self, operation):
        original = sqlite3.connect
        opened = []

        def connect(*args, **kwargs):
            db = original(*args, **kwargs)
            opened.append(db)
            return db

        try:
            with patch.object(experiment.sqlite3, "connect", side_effect=connect):
                result = operation()
            self.assertTrue(opened)
            for db in opened:
                with self.assertRaises(sqlite3.ProgrammingError, msg="evaluation retained a live SQLite handle"):
                    db.execute("SELECT 1")
            return result
        finally:
            for db in opened:
                db.close()

    def test_snapshot_closes_real_handle_after_success(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.sqlite3"
            CodeIndex(Store(path))
            result = self.observe(lambda: experiment._snapshot(path))
            self.assertEqual(result["files"], [])
            self.assertEqual(result["search_posting_count"], 0)

    def test_snapshot_closes_real_handle_after_query_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "memory.sqlite3"

            def refused():
                with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                    experiment._snapshot(path)

            self.observe(refused)

    def test_complete_sigkill_experiment_releases_parent_handles(self):
        report = self.observe(experiment.run_experiment)
        self.assertEqual(report["summary"]["sigkill_phases_reached"], 5)
        self.assertEqual(report["summary"]["precommit_phases_preserved_baseline"], 4)
        self.assertTrue(report["summary"]["postcommit_phase_recovered_complete_target"])
        self.assertFalse(report["summary"]["power_loss_certification"])
