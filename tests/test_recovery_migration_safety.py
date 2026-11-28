"""Issue 50: local operator checkpoints, not global Store startup certification."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from palimpsest import recovery_drill
from palimpsest.schema import SchemaCompatibilityError
from palimpsest.store import Store
from palimpsest.vector_migration import VectorMigration, digest, encoded, JOURNAL, HEADS, main
from palimpsest.vector_store import SQLiteVectorStore
from tests import test_vector_migration as fixtures


class MigrationSafetyTests(unittest.TestCase):
    setUp = fixtures.VectorMigrationTests.setUp
    plan = fixtures.VectorMigrationTests.plan
    start = fixtures.VectorMigrationTests.start
    finish = fixtures.VectorMigrationTests.finish
    snapshot = fixtures.VectorMigrationTests.snapshot
    reopen = fixtures.VectorMigrationTests.reopen

    def corrupt(self, sql, args=()):
        self.backend.db.execute(sql, args)
        self.backend.db.commit()

    def test_unknown_source_schema_refused_before_provider_or_journal_writes(self):
        plan = self.plan()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE schema_meta SET value='999' WHERE key='schema_version'")
        with self.assertRaisesRegex(ValueError, 'compatib'):
            self.m.start(plan, self.provider, approved=True)
        self.assertEqual(self.provider.calls, [])
        with self.assertRaisesRegex(ValueError, 'compatib'):
            self.reopen()
        self.assertIsNone(self.backend.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (JOURNAL,)).fetchone())

    def test_cli_refuses_partial_active_schema_before_writable_constructor(self):
        self.corrupt('DROP TABLE palimpsest_vectors')
        with patch('palimpsest.vector_migration.SQLiteVectorStore') as constructor:
            with self.assertRaises(sqlite3.Error):
                main(['start', '--source-db', self.source, '--vector-db', self.vectors,
                      '--namespace', 'synthetic-n', '--workspace', 'synthetic-w',
                      '--model', self.provider.model_id, '--dimension', '2', '--approve-data-writes'])
            constructor.assert_not_called()
        self.assertIsNone(self.backend.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='palimpsest_vectors'").fetchone())

    def test_partial_source_schema_and_unknown_migration_id_refuse(self):
        original = Path(self.source).read_bytes()
        vectors = '\n'.join(self.backend.db.iterdump())
        # Each corruption starts from its own valid disposable baseline. Never
        # use an already-refusing Store connection to repair a previous case.
        for name, sql in (
                ('unknown', "UPDATE schema_meta SET value='unknown-migration' WHERE key='migration_id'"),
                ('partial', 'DROP TABLE forget_events')):
            with self.subTest(corruption=name):
                path = Path(self.tmp.name) / (name + '-source.db')
                with closing(sqlite3.connect(self.source)) as source, closing(sqlite3.connect(path)) as db:
                    source.backup(db)
                    with db:
                        db.execute(sql)
                before = path.read_bytes()
                with self.assertRaisesRegex(SchemaCompatibilityError, 'compatib'):
                    Store(path, namespace='synthetic-n', workspace='synthetic-w', initialize=False)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(Path(self.source).read_bytes(), original)
                self.assertEqual('\n'.join(self.backend.db.iterdump()), vectors)
                self.assertEqual(self.provider.calls, [])

    def test_database_identity_change_invalidates_reviewed_plan(self):
        plan = self.plan()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE schema_meta SET value='replacement-identity' WHERE key='database_id'")
        source_before = Path(self.source).read_bytes()
        vectors_before = '\n'.join(self.backend.db.iterdump())
        # Identity-bound startup admission refuses before preflight/journaling,
        # rather than reaching the later migration-specific plan comparison.
        with self.assertRaisesRegex(SchemaCompatibilityError, 'compatib'):
            self.m.start(plan, self.provider, approved=True)
        self.assertEqual(Path(self.source).read_bytes(), source_before)
        self.assertEqual('\n'.join(self.backend.db.iterdump()), vectors_before)
        self.assertEqual(self.provider.calls, [])

    def test_unknown_future_journal_policy_refused_on_open_and_existing_handle(self):
        generation = self.start()
        raw = json.loads(self.backend.db.execute(f'SELECT plan FROM {JOURNAL}').fetchone()[0])
        raw['policy'] = 'future-unsupported-v999'
        raw.pop('plan_id')
        raw['plan_id'] = digest(raw)
        self.corrupt(f'UPDATE {JOURNAL} SET plan=?', (encoded(raw),))
        with self.assertRaisesRegex(ValueError, 'checkpoint|compatib'):
            self.reopen()
        calls = len(self.provider.calls)
        with self.assertRaisesRegex(ValueError, 'checkpoint|compatib'):
            self.m.resume(generation, self.provider, approved=True)
        self.assertEqual(len(self.provider.calls), calls)

    def test_missing_stage_or_head_table_is_not_repaired_by_start(self):
        generation = self.start()
        self.corrupt(f'DROP TABLE pm_stage_{generation}')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.m.dry_run(self.provider.model_id, 2)
        self.corrupt(f'DROP TABLE {HEADS}')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()

    def test_cursor_and_stage_population_must_be_one_durable_checkpoint(self):
        generation = self.start()
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        self.corrupt(f'UPDATE {JOURNAL} SET cursor=0')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        self.corrupt(f'UPDATE {JOURNAL} SET cursor=999')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()

    def test_unknown_state_dangling_head_and_orphan_stage_refused(self):
        generation = self.start()
        self.corrupt(f"UPDATE {JOURNAL} SET state='future-state'")
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        self.corrupt(f"UPDATE {JOURNAL} SET state='staging'")
        self.corrupt(f'INSERT INTO {HEADS} VALUES(?,?)', (self.m._scope(), 'a' * 32))
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        self.corrupt(f'DELETE FROM {HEADS}')
        self.corrupt('CREATE TABLE pm_stage_' + 'b' * 32 + '(key TEXT PRIMARY KEY,vector TEXT,metadata TEXT)')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()

    def test_changed_journal_layout_refused_without_implicit_alter(self):
        self.start()
        self.corrupt(f'ALTER TABLE {JOURNAL} ADD COLUMN future_writer TEXT')
        before = self.backend.db.total_changes
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        self.assertEqual(self.backend.db.total_changes, before)

    def test_missing_committed_head_refuses_instead_of_starting_new_lineage(self):
        generation = self.start()
        self.finish(generation)
        self.m.commit(generation, approved=True)
        self.corrupt(f'DELETE FROM {HEADS}')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.m.dry_run(self.provider.model_id, 2)

    def test_source_identity_change_after_verification_refuses_activation(self):
        generation = self.start()
        self.finish(generation)
        before = self.snapshot()
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE schema_meta SET value='replacement-identity' WHERE key='database_id'")
        source_before = Path(self.source).read_bytes()
        vectors_before = '\n'.join(self.backend.db.iterdump())
        calls_before = list(self.provider.calls)
        with self.assertRaisesRegex(SchemaCompatibilityError, 'compatib'):
            self.m.commit(generation, approved=True)
        self.assertEqual(self.snapshot(), before)
        # Admission never enters the activation/invalidation transaction: even
        # the verified checkpoint and stage remain untouched for operator review.
        self.assertEqual(self.m.status(generation)['state'], 'verified')
        self.assertEqual(Path(self.source).read_bytes(), source_before)
        self.assertEqual('\n'.join(self.backend.db.iterdump()), vectors_before)
        self.assertEqual(self.provider.calls, calls_before)

    def test_repeat_status_and_dry_run_do_not_advance_checkpoint(self):
        generation = self.start()
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        before = '\n'.join(self.backend.db.iterdump())
        for _ in range(3):
            self.assertEqual(self.reopen().status(generation)['cursor'], 1)
            self.m.dry_run(self.provider.model_id, 2)
        self.assertEqual('\n'.join(self.backend.db.iterdump()), before)
        self.finish(generation)
        self.m.commit(generation, approved=True)
        self.assertTrue(self.reopen().status(generation)['active_matches'])
        self.m.rollback(generation, approved=True)
        self.assertEqual(self.reopen().status(generation)['state'], 'rolled_back')

    def test_verified_restore_pair_on_new_paths_refuses_old_path_bound_generation(self):
        # Both source and vector writers are quiescent in this synthetic fixture.
        root = Path(self.tmp.name)
        source_backup, evidence = root / 'source-backup.db', root / 'source-backup.json'
        restored_source, restored_vectors = root / 'restored-source.db', root / 'restored-vectors.db'
        with self.store._connection() as db:
            identity = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
        recovery_drill.backup(self.source, source_backup, evidence, expected_database_id=identity)
        generation = self.start()
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        before = self.snapshot()
        vector_backup = root / 'vectors-backup.db'
        with closing(sqlite3.connect(vector_backup)) as db:
            self.backend.db.backup(db)
        self.finish(generation)
        self.m.commit(generation, approved=True)
        recovery_drill.restore_drill(source_backup, restored_source, evidence, expected_database_id=identity)
        with closing(sqlite3.connect(vector_backup)) as source, closing(sqlite3.connect(restored_vectors)) as target:
            source.backup(target)
        backend = SQLiteVectorStore(str(restored_vectors))
        self.addCleanup(backend.close)
        restored = VectorMigration(Store(restored_source, namespace='synthetic-n', workspace='synthetic-w',
                                         initialize=False), backend, trusted_local=True)
        self.assertEqual(backend.db.execute('SELECT * FROM palimpsest_vectors ORDER BY key').fetchall(), before)
        with self.assertRaisesRegex(ValueError, 'configuration mismatch'):
            restored.resume(generation, self.provider, approved=True)
        # No promoted service and no silent rewriting of the old path-bound plan.
        self.assertEqual(backend.db.execute(f'SELECT cursor FROM {JOURNAL}').fetchone()[0], 1)
        self.assertTrue(self.m.status(generation)['active_matches'])


    def test_missing_scope_reservation_index_is_not_silently_repaired(self):
        self.start()
        self.corrupt('DROP INDEX pm_migration_scope')
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            self.reopen()
        self.assertIsNone(self.backend.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='pm_migration_scope'").fetchone())


if __name__ == '__main__':
    unittest.main()
