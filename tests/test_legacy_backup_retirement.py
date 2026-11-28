"""Public legacy backup paths must not publish replay-incomplete artifacts."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from palimpsest import recovery
from palimpsest.service import Service
from palimpsest.store import Store


class LegacyBackupRetirementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source.db'
        self.target = self.root / 'new' / 'target.db'
        self.store = Store(self.source, namespace='synthetic', workspace='w')
        self.service = Service(self.store)
        self.service.dispatch('ingest_turn', {
            'conversation_id': 'c', 'session_id': 's', 'turn_id': 't',
            'content': 'remember that password=synthetic-retirement-secret'})
        self.key = Path(str(self.source) + '.capture-key')

    def assert_refusal(self, call):
        with self.assertRaisesRegex(ValueError, 'palimpsest.recovery_drill') as caught:
            call()
        message = str(caught.exception)
        self.assertIn('--evidence', message)
        self.assertIn('--expected-database-id', message)
        self.assertNotIn(str(self.source), message)
        self.assertNotIn('synthetic-retirement-secret', message)
        self.assertFalse(self.target.parent.exists())

    def test_direct_backup_and_restore_refuse_without_source_or_key_changes(self):
        with closing(sqlite3.connect(self.source)) as db:
            before = '\n'.join(db.iterdump())
        key = self.key.read_bytes()
        for function in (recovery.backup_database, recovery.restore_database):
            with self.subTest(function=function.__name__):
                self.assert_refusal(lambda: function(self.source, self.target))
                with closing(sqlite3.connect(self.source)) as db:
                    self.assertEqual('\n'.join(db.iterdump()), before)
                self.assertTrue(self.key.read_bytes() == key)

    def test_refusal_precedes_path_coercion_or_sqlite_access(self):
        class UnreadablePath:
            def __fspath__(self):
                raise AssertionError('legacy helper touched a path')
        with patch.object(recovery.sqlite3, 'connect', side_effect=AssertionError('opened SQLite')):
            for function in (recovery.backup_database, recovery.restore_database):
                self.assert_refusal(lambda: function(UnreadablePath(), UnreadablePath()))

    def test_missing_source_and_missing_key_never_create_replacements(self):
        self.key.unlink()
        missing = self.root / 'missing.db'
        for function in (recovery.backup_database, recovery.restore_database):
            for source in (self.source, missing):
                self.assert_refusal(lambda: function(source, self.target))
        self.assertFalse(missing.exists())
        self.assertFalse(self.key.exists())

    def test_existing_database_key_and_dangling_symlink_are_preserved(self):
        target = self.root / 'existing.db'
        target.write_bytes(b'keep database')
        key = Path(str(target) + '.capture-key')
        key.write_bytes(b'keep sidecar')
        alias = self.root / 'dangling.db'
        alias.symlink_to(self.root / 'absent.db')
        for function in (recovery.backup_database, recovery.restore_database):
            for destination in (target, alias, self.source):
                self.assert_refusal(lambda: function(self.source, destination))
        self.assertEqual(target.read_bytes(), b'keep database')
        self.assertEqual(key.read_bytes(), b'keep sidecar')
        self.assertTrue(alias.is_symlink())
        self.assertFalse(alias.exists())

    def test_service_dispatch_refuses_both_operations_without_backup_metadata(self):
        for operation, source_field in (('backup', 'source'), ('restore', 'backup')):
            with self.subTest(operation=operation):
                self.assert_refusal(lambda: self.service.dispatch(operation, {
                    source_field: str(self.source), 'destination': str(self.target)}))
        with closing(sqlite3.connect(self.source)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM backup_metadata').fetchone()[0], 0)
        # Service may append its existing error audit; no success is claimed.
        self.assertTrue(self.key.exists())

    def test_cli_subprocess_refuses_both_operations_on_disposable_database(self):
        key = self.key.read_bytes()
        before = self.source.read_bytes()
        with closing(sqlite3.connect(self.source)) as db:
            logical_before = '\n'.join(db.iterdump())
        inventory = {p.name for p in self.root.iterdir()}
        for operation in ('backup', 'restore'):
            process = subprocess.run([
                sys.executable, '-m', 'palimpsest.cli', '--db', str(self.source),
                '--namespace', 'synthetic', '--workspace', 'w', operation,
                str(self.source), str(self.target)],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(process.returncode, 1, process.stderr)
            self.assertEqual(process.stdout, '')
            self.assertIn('palimpsest.recovery_drill', process.stderr)
            self.assertNotIn('Traceback', process.stderr)
            self.assertNotIn('synthetic-retirement-secret', process.stderr)
            self.assertFalse(self.target.parent.exists())
            self.assertTrue(self.key.read_bytes() == key)
            self.assertEqual(self.source.read_bytes(), before)
            with closing(sqlite3.connect(self.source)) as db:
                self.assertEqual('\n'.join(db.iterdump()), logical_before)
            self.assertEqual({p.name for p in self.root.iterdir()}, inventory)

    def test_cli_refusal_never_creates_absent_configured_database(self):
        configured = self.root / 'absent-parent' / 'configured.db'
        source = self.root / 'absent-source.db'
        inventory = {p.name for p in self.root.iterdir()}
        for operation in ('backup', 'restore'):
            with self.subTest(operation=operation):
                process = subprocess.run([
                    sys.executable, '-m', 'palimpsest.cli', '--db', str(configured),
                    operation, str(source), str(self.target)],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 1, process.stderr)
                self.assertEqual(process.stdout, '')
                self.assertIn('palimpsest.recovery_drill', process.stderr)
                self.assertIn('--evidence', process.stderr)
                self.assertIn('--expected-database-id', process.stderr)
                self.assertNotIn('Traceback', process.stderr)
                self.assertFalse(configured.exists())
                self.assertFalse(configured.parent.exists())
                self.assertFalse(source.exists())
                self.assertFalse(self.target.parent.exists())
                self.assertEqual({p.name for p in self.root.iterdir()}, inventory)

    def test_cli_refusal_preserves_unmigrated_existing_configured_database(self):
        configured = self.root / 'legacy-configured.db'
        with closing(sqlite3.connect(configured)) as db:
            db.execute('CREATE TABLE legacy (value TEXT)')
            db.execute('INSERT INTO legacy VALUES (?)', ('keep synthetic fixture',))
            db.commit()
        before = configured.read_bytes()
        inventory = {p.name for p in self.root.iterdir()}
        for operation in ('backup', 'restore'):
            with self.subTest(operation=operation):
                process = subprocess.run([
                    sys.executable, '-m', 'palimpsest.cli', '--db', str(configured),
                    operation, str(self.source), str(self.target)],
                    capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 1, process.stderr)
                self.assertEqual(process.stdout, '')
                self.assertIn('palimpsest.recovery_drill', process.stderr)
                self.assertNotIn('Traceback', process.stderr)
                self.assertEqual(configured.read_bytes(), before)
                self.assertEqual({p.name for p in self.root.iterdir()}, inventory)

    def test_keyless_legacy_database_also_refuses_instead_of_false_verification(self):
        keyless = self.root / 'keyless.db'
        with closing(sqlite3.connect(keyless)) as db:
            db.execute('CREATE TABLE legacy (value TEXT)')
            db.commit()
        for function in (recovery.backup_database, recovery.restore_database):
            self.assert_refusal(lambda: function(keyless, self.target))
        self.assertFalse(Path(str(keyless) + '.capture-key').exists())


if __name__ == '__main__':
    unittest.main()
