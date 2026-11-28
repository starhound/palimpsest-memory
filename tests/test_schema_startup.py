"""Store/Service startup admission uses disposable databases only."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from palimpsest import schema
from palimpsest.store import Store
from palimpsest.service import Service


@contextmanager
def connection(path):
    db = sqlite3.connect(path)
    try:
        with db:
            yield db
    finally:
        db.close()


class SchemaStartupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'

    def dump(self, path=None):
        with connection(path or self.path) as db:
            return '\n'.join(db.iterdump())

    def baseline(self):
        """Build the prior exact schema without ever disabling a trigger.

        Populate synthetic tables before installing immutable fixture triggers.
        This is not an upgrade/restore operator or a production copy recipe.
        """
        baseline = Path(self.tmp.name) / 'baseline.db'
        with connection(self.path) as source, connection(baseline) as target:
            objects = source.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
            for kind, name, sql in objects:
                if kind != 'table' or name.startswith(('store_schema_', 'memory_fts_')):
                    continue
                target.execute(sql)
                if name == 'memory_fts':
                    rows = source.execute('SELECT rowid,content FROM memory_fts').fetchall()
                    target.executemany('INSERT INTO memory_fts(rowid,content) VALUES(?,?)', rows)
                else:
                    rows = source.execute('SELECT * FROM "' + name + '"').fetchall()
                    if rows:
                        marks = ','.join('?' for _ in rows[0])
                        target.executemany('INSERT INTO "' + name + '" VALUES(' + marks + ')', rows)
            for kind, name, sql in objects:
                if kind in ('index', 'trigger') and not name.startswith('store_schema_'):
                    target.execute(sql)
            identity = source.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        return baseline, identity

    def test_fresh_checkpoint_and_reopen_have_no_ddl_or_data_normalization(self):
        store = Store(self.path)
        row = store.remember('synthetic startup marker', 'test')
        with connection(self.path) as db:
            phases = db.execute('SELECT phase FROM store_schema_checkpoints ORDER BY phase').fetchall()
            db.execute("UPDATE memories SET provenance_status='legacy',provenance_complete='1' WHERE id=?", (row['id'],))
        self.assertEqual(phases, [('post',), ('pre',)])
        before = self.dump()
        with patch.object(Store, '_migrate', side_effect=AssertionError('must not migrate')):
            reopened = Store(self.path)
            self.assertEqual(reopened.inspect(row['id'])['content'], row['content'])
        self.assertEqual(self.dump(), before)
        self.assertEqual(reopened.schema_status()['postcondition'], schema.BASELINE)

    def test_unknown_metadata_refused_without_startup_ddl(self):
        Store(self.path)
        with connection(self.path) as db:
            db.execute("UPDATE schema_meta SET value='future' WHERE key='schema_version'")
        before = self.path.read_bytes()
        for options in ({}, {'read_only': True}, {'initialize': False}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'schema'):
                Store(self.path, **options)
            self.assertEqual(self.path.read_bytes(), before)

    def test_pinned_v1_bindingless_schema_is_refused_byte_unchanged(self):
        fixture = json.loads((Path(__file__).with_name('fixtures') / 'store_startup_v1_ddl.json').read_text())
        self.assertEqual(fixture['source_commit'], '59f4af3cfa6d2aaae22a0b0558c9528e3c9e60cb')
        old_core = {r[1] for r in fixture['ddl'] if not r[1].startswith('store_schema_')}
        with connection(self.path) as db:
            for kind in ('table', 'index', 'trigger'):
                for row_kind, name, table, sql in fixture['ddl']:
                    if row_kind == kind and not name.startswith('memory_fts_'):
                        db.execute(sql)
            db.executemany('INSERT INTO schema_meta VALUES(?,?)', fixture['metadata'])
            db.executemany('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)', fixture['checkpoints'])
            actual = [[k, n, t, schema._normal(sql)] for k, n, t, sql in db.execute(
                'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY name') if n in old_core and sql]
            self.assertEqual(schema._digest(actual), fixture['core_fingerprint'])
            self.assertNotEqual(fixture['core_fingerprint'], schema.BASELINE)
        before = self.path.read_bytes()
        identity = dict(fixture['metadata'])['database_id']
        for options in ({}, {'read_only': True}, {'initialize': False},
                        {'schema_migration': 'store-startup-v1', 'expected_database_id': identity},
                        {'schema_migration': schema.MIGRATION, 'expected_database_id': identity}):
            with self.subTest(options=options), self.assertRaises(schema.SchemaCompatibilityError):
                Store(self.path, **options)
            self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_identity_bound_adoption_is_idempotent_and_data_preserving(self):
        store = Store(self.path)
        store.remember('synthetic pre-ledger marker', 'test')
        baseline, identity = self.baseline()
        before = self.dump(baseline)
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(baseline)
        self.assertEqual(self.dump(baseline), before)
        for migration, ident in ((schema.MIGRATION, 'wrong'), ('unknown', identity), (schema.MIGRATION, None)):
            with self.subTest(migration=migration, identity=ident), self.assertRaisesRegex(ValueError, 'schema'):
                Store(baseline, schema_migration=migration, expected_database_id=ident)
            self.assertEqual(self.dump(baseline), before)
        with patch.object(Store, '_migrate', side_effect=AssertionError('no data migration')):
            adopted = Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity)
        self.assertEqual(adopted.schema_status()['precondition'], schema.BASELINE)
        after = self.dump(baseline)
        Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity)
        self.assertEqual(self.dump(baseline), after)
        self.assertEqual(adopted.list_facts()[0]['content'], 'synthetic pre-ledger marker')
        for line in before.splitlines():
            self.assertIn(line, after)

    def test_partial_schema_is_not_repaired(self):
        with connection(self.path) as db:
            db.execute('CREATE TABLE memories(id TEXT PRIMARY KEY)')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_service_rechecks_before_any_initializer_or_audit(self):
        store = Store(self.path)
        with connection(self.path) as db:
            db.execute("UPDATE schema_meta SET value='future' WHERE key='migration_id'")
        before = self.dump()
        with self.assertRaisesRegex(ValueError, 'schema'):
            Service(store)
        self.assertEqual(self.dump(), before)

    def test_retained_service_and_store_refuse_mixed_writer_state(self):
        store = Store(self.path)
        service = Service(store)
        with connection(self.path) as db:
            db.execute("UPDATE schema_meta SET value='future' WHERE key='schema_version'")
        before = self.dump()
        for operation, args in (('remember', {'content': 'must not write', 'source': 'test'}), ('health', {})):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, 'schema'):
                service.dispatch(operation, args)
        with self.assertRaisesRegex(ValueError, 'schema'):
            store.remember('must not write', 'test')
        with self.assertRaisesRegex(ValueError, 'schema'):
            store.list_facts()
        self.assertEqual(self.dump(), before)

    def test_all_store_initializers_rollback_and_retry(self):
        for index, module in enumerate(('audit', 'retention', 'source_turns', 'capture_consent')):
            path = Path(self.tmp.name) / f'interrupted-{index}.db'
            with self.subTest(module=module):
                with patch('palimpsest.' + module + '.initialize', side_effect=RuntimeError('interrupted')):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        Store(path)
                with connection(path) as db:
                    self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall(), [])
                Store(path)
                Store(path)

    def test_process_exit_before_and_after_atomic_commit(self):
        for phase in ('pre', 'ddl', 'post', 'committed'):
            with self.subTest(phase=phase):
                path = Path(self.tmp.name) / (phase + '.db')
                code = f'''
import os
from unittest.mock import patch
from palimpsest import schema
from palimpsest.store import Store, _TransactionalConnection
phase = {phase!r}
def interrupted(original):
    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        os._exit(73)
    return call
if phase == 'pre':
    schema.begin = interrupted(schema.begin)
elif phase == 'ddl':
    Store._migrate = interrupted(Store._migrate)
elif phase == 'post':
    schema.finish = interrupted(schema.finish)
else:
    original = _TransactionalConnection.execute
    def execute(self, sql, *args, **kwargs):
        result = original(self, sql, *args, **kwargs)
        if sql == 'COMMIT':
            os._exit(73)
        return result
    _TransactionalConnection.execute = execute
Store({str(path)!r})
'''
                result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 73, result.stderr)
                with connection(path) as db:
                    names = db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
                self.assertEqual(bool(names), phase == 'committed')
                store = Store(path)
                before = self.dump(path)
                Store(path)
                self.assertEqual(self.dump(path), before)
                self.assertEqual(store.schema_status()['state'], 'complete')

    def test_persisted_pre_only_and_unknown_checkpoint_are_not_resumed(self):
        Store(self.path)
        baseline, identity = self.baseline()
        with connection(baseline) as db:
            db.execute('BEGIN IMMEDIATE')
            schema.begin(db, identity, schema.BASELINE)
        before = self.dump(baseline)
        for options in ({}, {'schema_migration': schema.MIGRATION, 'expected_database_id': identity}):
            with self.assertRaisesRegex(ValueError, 'schema'):
                Store(baseline, **options)
            self.assertEqual(self.dump(baseline), before)
        # Even an additional checkpoint in an otherwise complete ledger refuses.
        with connection(self.path) as db:
            db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
                       ('future-step', 'post', 'complete', 2, 2, identity, schema.BASELINE, schema.BASELINE))
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(self.path)

    def test_wrong_reader_writer_and_fingerprints_refuse(self):
        Store(self.path)
        with connection(self.path) as db:
            db.execute('BEGIN')
            for versions in ({'reader_version': schema.READER_VERSION + 1},
                             {'writer_version': schema.WRITER_VERSION + 1},
                             {'reader_version': 1}, {'writer_version': 1}):
                with self.subTest(versions=versions), self.assertRaisesRegex(ValueError, 'schema'):
                    schema.validate(db, **versions)
        baseline, identity = self.baseline()
        with connection(baseline) as db:
            db.execute(schema.TABLE_SQL)
            for sql in schema.TRIGGERS.values():
                db.execute(sql)
            db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
                       (schema.MIGRATION, 'pre', 'complete', 1, 1, identity, 'unknown fingerprint', schema.BASELINE))
            db.execute('INSERT INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)',
                       (schema.MIGRATION, 'post', 'in_progress', 1, 1, identity, 'unknown fingerprint', schema.BASELINE))
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(baseline)

    def test_explicit_adoption_interruption_retries_without_data_changes(self):
        Store(self.path).remember('synthetic adoption retry marker', 'test')
        baseline, identity = self.baseline()
        before = self.dump(baseline)
        original = schema.finish
        def fail_after_post(db):
            original(db)
            raise RuntimeError('lost before commit')
        with patch('palimpsest.schema.finish', side_effect=fail_after_post):
            with self.assertRaisesRegex(RuntimeError, 'lost before commit'):
                Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity)
        self.assertEqual(self.dump(baseline), before)
        Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity)

    def test_missing_or_changed_core_definition_is_not_repaired(self):
        Store(self.path)
        baseline, identity = self.baseline()
        with connection(baseline) as db:
            db.execute('ALTER TABLE memories ADD COLUMN future_column TEXT')
        before = self.dump(baseline)
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity)
        self.assertEqual(self.dump(baseline), before)

    def test_checkpoint_immutability_includes_replace(self):
        Store(self.path)
        with connection(self.path) as db:
            row = db.execute('SELECT * FROM store_schema_checkpoints LIMIT 1').fetchone()
            for statement, params in (
                ("UPDATE store_schema_checkpoints SET state='in_progress'", ()),
                ('DELETE FROM store_schema_checkpoints', ()),
                ('INSERT OR REPLACE INTO store_schema_checkpoints VALUES(?,?,?,?,?,?,?,?)', row),
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement, params)

    def test_reserved_checkpoint_names_are_case_insensitive(self):
        store = Store(self.path)
        baseline, identity = self.baseline()
        for path in (self.path, baseline):
            with self.subTest(path=path):
                # SQLite identifiers are case-insensitive. A future binary's
                # reserved ledger object cannot evade admission via spelling.
                with connection(path) as db:
                    db.execute('CREATE TABLE STORE_SCHEMA_FUTURE_STEP (version INTEGER)')
                before = path.read_bytes()
                for options in ({}, {'read_only': True},
                                {'schema_migration': schema.MIGRATION,
                                 'expected_database_id': identity}):
                    with self.assertRaisesRegex(ValueError, 'schema'):
                        Store(path, **options)
                    self.assertEqual(path.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, 'schema'):
            store.list_facts()

    def test_concurrent_explicit_adoption_is_one_identity_bound_checkpoint(self):
        Store(self.path).remember('synthetic concurrent adoption marker', 'test')
        baseline, identity = self.baseline()
        errors, completed = [], []
        barrier = threading.Barrier(8)
        def worker():
            try:
                barrier.wait(timeout=10)
                store = Store(baseline, schema_migration=schema.MIGRATION,
                              expected_database_id=identity)
                completed.append(store.schema_status())
            except BaseException as exc:
                errors.append(exc)
        workers = [threading.Thread(target=worker) for _ in range(8)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=20)
        self.assertFalse(any(thread.is_alive() for thread in workers))
        self.assertEqual(errors, [])
        self.assertEqual(len(completed), 8)
        self.assertEqual({r['database_id'] for r in completed}, {identity})
        with connection(baseline) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM store_schema_checkpoints').fetchone()[0], 2)
        self.assertEqual([r['content'] for r in Store(baseline).list_facts()],
                         ['synthetic concurrent adoption marker'])

    def test_disposable_restore_based_rollback_preserves_versions_and_memory(self):
        Store(self.path).remember('synthetic restore marker', 'test')
        baseline, identity = self.baseline()
        backup = Path(self.tmp.name) / 'quiescent-backup.db'
        restored = Path(self.tmp.name) / 'isolated-restore.db'
        with connection(baseline) as source, connection(backup) as target:
            source.backup(target)
        Store(baseline, schema_migration=schema.MIGRATION, expected_database_id=identity).remember('new-only marker', 'test')
        original = baseline.read_bytes()
        with connection(backup) as source, connection(restored) as target:
            source.backup(target)
        with self.assertRaisesRegex(ValueError, 'schema'):
            Store(restored)
        store = Store(restored, schema_migration=schema.MIGRATION, expected_database_id=identity)
        self.assertEqual([r['content'] for r in store.list_facts()], ['synthetic restore marker'])
        self.assertEqual(baseline.read_bytes(), original)
        Service(store).dispatch('health', {})

    def test_concurrent_fresh_startup_counts_every_completion(self):
        errors, completed = [], []
        barrier = threading.Barrier(8)
        def worker():
            try:
                barrier.wait(timeout=10)
                completed.append(Store(self.path).schema_status())
            except BaseException as exc:
                errors.append(exc)
        workers = [threading.Thread(target=worker) for _ in range(8)]
        for worker_thread in workers:
            worker_thread.start()
        for worker_thread in workers:
            worker_thread.join(timeout=20)
        self.assertFalse(any(worker_thread.is_alive() for worker_thread in workers))
        self.assertEqual(errors, [])
        self.assertEqual(len(completed), 8)
        self.assertEqual(len({r['database_id'] for r in completed}), 1)

    def test_concurrent_wal_and_rollback_startup_and_request_replay(self):
        for mode in ('WAL', 'DELETE'):
            path = Path(self.tmp.name) / (mode + '.db')
            Store(path)
            with connection(path) as db:
                self.assertEqual(db.execute('PRAGMA journal_mode=' + mode).fetchone()[0].upper(), mode)
            for attempt in range(5):
                with self.subTest(mode=mode, attempt=attempt):
                    barrier = threading.Barrier(8)
                    errors, completed = [], []
                    def worker():
                        try:
                            barrier.wait(timeout=10)
                            completed.append(Store(path).remember('concurrent marker', 'test', request_id='same'))
                        except BaseException as exc:
                            errors.append(exc)
                    workers = [threading.Thread(target=worker) for _ in range(8)]
                    for thread in workers:
                        thread.start()
                    for thread in workers:
                        thread.join(timeout=20)
                    self.assertFalse(any(thread.is_alive() for thread in workers))
                    self.assertEqual(errors, [])
                    self.assertEqual(len(completed), 8)
                    self.assertEqual(len({row['id'] for row in completed}), 1)
            self.assertEqual(len(Store(path).list_facts()), 1)


if __name__ == '__main__':
    unittest.main()
