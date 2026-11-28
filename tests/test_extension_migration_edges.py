"""Additional issue-50 interruption and compatibility edges (synthetic only)."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

from palimpsest import extension_migrations as migrations
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_extension_migrations import ExtensionMigrationTests


class ExtensionMigrationEdgeTests(unittest.TestCase):
    setUp = ExtensionMigrationTests.setUp
    dump = ExtensionMigrationTests.dump

    def test_process_exit_inside_every_real_schema_script_retries_cleanly(self):
        script = '''
import os, sys
from palimpsest.store import Store, _TransactionalConnection
from palimpsest.service import Service
original = _TransactionalConnection.executescript
def interrupted(db, sql):
    if sys.argv[2] in sql:
        # Execute actual DDL, not just an entry hook, then die before post seal.
        original(db, sql)
        os._exit(79)
    return original(db, sql)
_TransactionalConnection.executescript = interrupted
# Code-index schemas now execute complete statements without executescript's
# implicit commit. Interrupt that actual DDL path as well, preserving the same
# rollback/retry assertions for every extension.
original_execute = _TransactionalConnection.execute
def interrupted_execute(db, sql, *args, **kwargs):
    result = original_execute(db, sql, *args, **kwargs)
    if sys.argv[2] in sql:
        os._exit(79)
    return result
_TransactionalConnection.execute = interrupted_execute
Service(Store(sys.argv[1]))
'''
        before = self.dump()
        for marker in ('CREATE TABLE IF NOT EXISTS principals',
                       'CREATE TABLE IF NOT EXISTS prospective_memory',
                       'CREATE TABLE IF NOT EXISTS gists',
                       'CREATE TABLE IF NOT EXISTS code_repositories',
                       'CREATE TABLE IF NOT EXISTS code_context_documents'):
            result = subprocess.run([sys.executable, '-c', script, str(self.path), marker],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 79, result.stderr)
            self.assertEqual(self.dump(), before)
        Service(self.store)
        with self.store.transaction() as db:
            self.assertEqual(set(migrations.validate(db)), set(migrations.EXTENSIONS))

    def test_service_bootstrap_joins_outer_transaction_and_rolls_back(self):
        before = self.dump()
        with self.assertRaisesRegex(RuntimeError, 'outer aborted'):
            with self.store.transaction():
                service = Service(self.store)
                service.dispatch('prospective_add', {'content': 'synthetic nested marker'})
                with service.code_index._conn() as db:
                    self.assertEqual(db.execute('SELECT 1').fetchone()[0], 1)
                raise RuntimeError('outer aborted')
        self.assertEqual(before, self.dump())
        Service(self.store)

    def test_reader_and_writer_fences_are_exact_and_read_only(self):
        Service(self.store)
        before = self.dump()
        for options in ({'reader_version': 0}, {'writer_version': 0},
                        {'reader_version': 2}, {'writer_version': 2}):
            with self.subTest(options=options), self.store.transaction() as db:
                with self.assertRaises(migrations.ExtensionCompatibilityError):
                    migrations.validate(db, **options)
        self.assertEqual(before, self.dump())

    def test_optional_pagination_security_triggers_are_exact_not_prefix_bypass(self):
        service = Service(self.store)
        service.dispatch('search_page', {'query': 'synthetic nothing'})
        Service(Store(self.path))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute('DROP TRIGGER search_page_credentials_insert')
            db.execute('CREATE TRIGGER search_page_credentials_insert AFTER INSERT ON credentials BEGIN SELECT 1; END')
            db.commit()
        before = self.path.read_bytes()
        with self.assertRaises(migrations.ExtensionCompatibilityError):
            service.dispatch('health', {})
        self.assertEqual(before, self.path.read_bytes())

    def test_restore_of_checkpointed_snapshot_preserves_ledger_and_old_memory(self):
        Service(self.store)
        old = self.store.remember('synthetic checkpointed snapshot marker', 'test')
        snapshot = Path(self.tmp.name) / 'checkpointed.db'
        restored = Path(self.tmp.name) / 'checkpointed-restored.db'
        with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        self.store.remember('synthetic post-snapshot marker', 'test')
        current = self.dump()
        with closing(sqlite3.connect(snapshot)) as source, closing(sqlite3.connect(restored)) as target:
            source.backup(target)
        service = Service(Store(restored))
        self.assertEqual(service.store.inspect(old['id'])['content'], old['content'])
        with service.store.transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], 1)
            self.assertEqual(set(migrations.validate(db)), set(migrations.EXTENSIONS))
        self.assertEqual(current, self.dump())


# Imported fixture class must not run its tests a second time in this module.
del ExtensionMigrationTests

if __name__ == '__main__':
    unittest.main()
