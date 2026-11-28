"""Integrity probes own their SQLite connection, including refusal paths."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from palimpsest.recovery import integrity_check


class IntegrityProbeCustodyTests(unittest.TestCase):
    def check_owned(self, corrupt):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'probe.sqlite3'
            if corrupt:
                path.write_bytes(b'not-a-sqlite-database' * 100)
            else:
                with closing(sqlite3.connect(path)) as db:
                    db.execute('CREATE TABLE synthetic(x)')
                    db.commit()
            before = path.read_bytes()
            original = sqlite3.connect
            handles = []
            def opened(*a, **k):
                db = original(*a, **k)
                handles.append(db)
                return db
            try:
                with patch('sqlite3.connect', side_effect=opened):
                    report = integrity_check(path)
                self.assertEqual(report['status'], 'error' if corrupt else 'ok')
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(len(handles), 1)
                with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed'):
                    handles[0].execute('SELECT 1')
            finally:
                for db in handles:
                    db.close()

    def test_success_closes_without_mutating_source(self):
        self.check_owned(False)

    def test_database_error_closes_without_mutating_source(self):
        self.check_owned(True)

    def test_missing_database_refuses_without_creation(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'missing.sqlite3'
            self.assertEqual(integrity_check(path)['status'], 'error')
            self.assertFalse(path.exists())
