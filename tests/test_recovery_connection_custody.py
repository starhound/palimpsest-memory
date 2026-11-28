"""Recovery setup must close refused handles before ownership transfer."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest import recovery_drill as recovery
from palimpsest.store import Store


class RecoveryConnectionCustodyTests(unittest.TestCase):
    def test_public_backup_closes_refused_setup_without_retry_or_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source.sqlite3'
            store = Store(source, namespace='custody', workspace='recovery')
            store.remember('synthetic recovery custody evidence', 'test')
            original_connect = sqlite3.connect
            with closing(original_connect(source)) as db:
                identity = db.execute(
                    "SELECT value FROM schema_meta WHERE key='database_id'"
                ).fetchone()[0]
            before = source.read_bytes()
            target, evidence = root / 'backup.sqlite3', root / 'backup.json'
            for stage in ('query_only', 'trusted_schema', 'progress_handler'):
                for error_type in (sqlite3.OperationalError, KeyboardInterrupt):
                    with self.subTest(stage=stage, error=error_type.__name__):
                        failure = error_type('synthetic setup refusal')
                        opened = []

                        class RefusedConnection(sqlite3.Connection):
                            def execute(self, sql, *args, _stage=stage, _failure=failure, **kwargs):
                                if (_stage == 'query_only' and sql == 'PRAGMA query_only=ON') or (
                                    _stage == 'trusted_schema' and sql == 'PRAGMA trusted_schema=OFF'
                                ):
                                    raise _failure
                                return super().execute(sql, *args, **kwargs)

                            def set_progress_handler(self, *args, _stage=stage, _failure=failure, **kwargs):
                                if _stage == 'progress_handler':
                                    raise _failure
                                return super().set_progress_handler(*args, **kwargs)

                        def connect(*args, _factory=RefusedConnection, _opened=opened, **kwargs):
                            db = original_connect(*args, factory=_factory, **kwargs)
                            _opened.append(db)
                            return db

                        try:
                            with patch.object(recovery.sqlite3, 'connect', side_effect=connect):
                                with self.assertRaises(error_type) as caught:
                                    recovery.backup(source, target, evidence,
                                                    expected_database_id=identity)
                            self.assertIs(caught.exception, failure)
                            self.assertEqual(len(opened), 1, 'a refusal must not retry')
                            self.assertEqual(source.read_bytes(), before)
                            self.assertFalse(target.exists())
                            self.assertFalse(evidence.exists())
                            self.assertEqual(list(root.glob('.recovery-*')), [])
                            for suffix in recovery.SIDECARS:
                                self.assertFalse(Path(str(source) + suffix).exists())
                            with self.assertRaises(sqlite3.ProgrammingError):
                                sqlite3.Connection.execute(opened[0], 'SELECT 1')
                        finally:
                            # Retain real handles so GC cannot hide RED; clean up
                            # deterministically even when the custody assertion fails.
                            for db in opened:
                                db.close()
            report = recovery.backup(source, target, evidence, expected_database_id=identity)
            restored = recovery.restore_drill(
                target, root / 'restored.sqlite3', evidence, expected_database_id=identity
            )
            self.assertEqual(report['status'], 'verified')
            self.assertEqual(restored['status'], 'verified')
            self.assertEqual(report['snapshot'], restored['snapshot'])
            self.assertEqual(source.read_bytes(), before)
