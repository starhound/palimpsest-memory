"""Real SQLite handle custody before Store initialization returns to its caller."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.store import Store, _TransactionalConnection


class ConnectionAdmissionTests(unittest.TestCase):
    def test_initialization_refusal_closes_handle_and_preserves_original_error(self):
        original_connect = sqlite3.connect
        for stage in ('row_factory', 'create_function', 'busy_timeout'):
            for failure_type in (sqlite3.OperationalError, KeyboardInterrupt):
                with self.subTest(stage=stage, failure_type=failure_type.__name__):
                    failure = failure_type('synthetic initialization refusal')
                    opened = []
                    class FaultConnection(_TransactionalConnection):
                        def __setattr__(self, name, value, stage=stage, failure=failure):
                            if stage == 'row_factory' and name == 'row_factory':
                                raise failure
                            return super().__setattr__(name, value)
                        def create_function(self, *args, stage=stage, failure=failure, **kwargs):
                            if stage == 'create_function':
                                raise failure
                            return super().create_function(*args, **kwargs)
                        def execute(self, sql, *args, stage=stage, failure=failure, **kwargs):
                            if stage == 'busy_timeout' and sql == 'PRAGMA busy_timeout=30000':
                                raise failure
                            return super().execute(sql, *args, **kwargs)
                    def connect(*args, opened=opened, _fault_factory=FaultConnection, **kwargs):
                        kwargs['factory'] = _fault_factory
                        db = original_connect(*args, **kwargs)
                        opened.append(db)
                        return db
                    with tempfile.TemporaryDirectory() as directory:
                        store = Store(Path(directory) / 'memory.sqlite3')
                        before = Path(store._path).read_bytes()
                        try:
                            with patch('sqlite3.connect', side_effect=connect):
                                with self.assertRaises(failure_type) as caught:
                                    store._open_connection()
                            self.assertIs(caught.exception, failure)
                            self.assertEqual(len(opened), 1)
                            with self.assertRaises(sqlite3.ProgrammingError):
                                # Bypass fault overrides: inspect the actual SQLite handle.
                                sqlite3.Connection.execute(opened[0], 'SELECT 1')
                            self.assertEqual(Path(store._path).read_bytes(), before)
                        finally:
                            for db in opened:
                                db.close()

    def test_successful_connection_retains_temporal_function_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'memory.sqlite3')
            with store._connection() as db:
                self.assertIs(db.row_factory, sqlite3.Row)
                self.assertEqual(db.execute('PRAGMA busy_timeout').fetchone()[0], 30000)
                self.assertEqual(db.execute("SELECT palimpsest_instant('2026-01-01T00:00:00Z')").fetchone()[0],
                                 db.execute("SELECT palimpsest_instant('2026-01-01T01:00:00+01:00')").fetchone()[0])
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')
            self.assertEqual(store.health()['status'], 'ok')
