"""Failed read-snapshot admission must relinquish the real SQLite handle."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember
from palimpsest import schema
from palimpsest.store import Store, _TransactionalConnection


class ReadAdmissionTests(unittest.TestCase):
    def test_failed_rollback_still_closes_unadmitted_read_connection(self):
        original_connect = sqlite3.connect
        for stage in ('begin', 'validation'):
            for failure_type in (sqlite3.OperationalError, KeyboardInterrupt):
                with self.subTest(stage=stage, failure_type=failure_type.__name__):
                    admission_error = sqlite3.OperationalError('synthetic admission refusal')
                    rollback_error = failure_type('synthetic rollback refusal')
                    opened = []

                    class FaultConnection(_TransactionalConnection):
                        def execute(self, sql, *args, stage=stage, failure=admission_error, **kwargs):
                            if stage == 'begin' and sql == 'BEGIN':
                                raise failure
                            return super().execute(sql, *args, **kwargs)

                        def rollback(self, failure=rollback_error):
                            raise failure

                    def connect(*args, opened=opened, _fault_factory=FaultConnection, **kwargs):
                        kwargs['factory'] = _fault_factory
                        db = original_connect(*args, **kwargs)
                        opened.append(db)
                        return db

                    with tempfile.TemporaryDirectory() as directory:
                        store = Store(Path(directory) / 'memory.sqlite3')
                        before = Path(store._path).read_bytes()
                        try:
                            with patch('sqlite3.connect', side_effect=connect), patch.object(
                                    schema, 'validate', side_effect=admission_error):
                                with self.assertRaises(failure_type) as caught:
                                    with store.read_session():
                                        self.fail('unadmitted read body must never execute')
                            self.assertIs(caught.exception, rollback_error)
                            self.assertIs(caught.exception.__context__, admission_error)
                            self.assertEqual(len(opened), 1)
                            with self.assertRaises(sqlite3.ProgrammingError):
                                sqlite3.Connection.execute(opened[0], 'SELECT 1')
                            self.assertIsNone(getattr(store._session_state(), 'db', None))
                            self.assertEqual(Path(store._path).read_bytes(), before)
                            with store.read_session():
                                self.assertEqual(store.health()['status'], 'ok')
                        finally:
                            for db in opened:
                                db.close()

    def test_public_search_recovers_after_failed_admission_and_rollback(self):
        with isolated_environment(), fixture_service() as service:
            row = remember(service, 'Synthetic cobalt orchard project marker', visibility='workspace')
            args = {'query': 'cobalt orchard', 'limit': 3}
            baseline = service.dispatch('search', args, principal=ACTOR)
            self.assertIn(row['id'], [r['id'] for r in baseline['results']])
            store = service.store
            before = Path(store._path).read_bytes()
            opened = []
            admission_error = sqlite3.OperationalError('synthetic validation refusal')
            rollback_error = sqlite3.OperationalError('synthetic rollback refusal')
            original_connect = sqlite3.connect

            class FaultConnection(_TransactionalConnection):
                def rollback(self):
                    raise rollback_error

            def connect(*args, **kwargs):
                kwargs['factory'] = FaultConnection
                db = original_connect(*args, **kwargs)
                opened.append(db)
                return db

            try:
                with patch('sqlite3.connect', side_effect=connect), patch.object(
                        schema, 'validate', side_effect=admission_error):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        service.dispatch('search', args, principal=ACTOR)
                self.assertIs(caught.exception, rollback_error)
                self.assertEqual(len(opened), 1)
                with self.assertRaises(sqlite3.ProgrammingError):
                    sqlite3.Connection.execute(opened[0], 'SELECT 1')
                self.assertIsNone(getattr(store._session_state(), 'db', None))
                self.assertEqual(Path(store._path).read_bytes(), before)
                self.assertEqual(service.dispatch('search', args, principal=ACTOR), baseline)
            finally:
                for db in opened:
                    db.close()
