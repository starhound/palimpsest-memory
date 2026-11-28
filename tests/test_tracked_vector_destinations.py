"""Durable SQLite destination controls; disposable DBs and fake providers only."""
import os
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest.research import ResearchLayer
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests import test_vector_provenance as provenance


class TrackedDestinationTests(unittest.TestCase):
    def setUp(self):
        provenance.VectorProvenanceTests.setUp(self)
        telemetry = patch.dict(os.environ, {'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        telemetry.start()
        self.addCleanup(telemetry.stop)
        network = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        network.start()
        self.addCleanup(network.stop)
        self.a = self.backend
        self.b = SQLiteVectorStore(str(Path(self.tmp.name) / 'B.db'))
        self.addCleanup(self.b.close)

    def reopen(self, backend):
        store = Store(Path(self.tmp.name) / 'memories.db', namespace='n', workspace='w')
        layer = ResearchLayer(store)
        layer.vector_store = backend
        layer.vector_provider = provenance.StubProvider()
        return layer

    def mutate(self):
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))

    def test_restart_switch_empty_B_cannot_discharge_A_then_known_A_retry(self):
        self.research.embed_current_memories()
        self.mutate()
        worker = self.reopen(self.b).forget_cleanup_process()
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertIsNotNone(self.a.get(self.fact['id']))
        self.assertEqual(self.reopen(self.a).forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.a.get(self.fact['id']))

    def test_populated_B_is_not_prior_A_binding(self):
        self.research.embed_current_memories()
        self.b.upsert(self.fact['id'], *self.a.get(self.fact['id']))
        before = '\n'.join(self.b.db.iterdump())
        self.mutate()
        self.assertEqual(self.reopen(self.b).forget_cleanup_process()['pending'], 1)
        self.assertEqual('\n'.join(self.b.db.iterdump()), before)
        self.assertIsNotNone(self.a.get(self.fact['id']))

    def test_partial_write_switch_and_retry_survives_reopen(self):
        upsert = self.a.upsert
        def partial(*args, **kwargs):
            upsert(*args, **kwargs)
            raise RuntimeError('synthetic failure after durable write')
        with patch.object(self.a, 'upsert', side_effect=partial), self.assertRaises(RuntimeError):
            self.research.embed_current_memories()
        self.assertEqual(self.reopen(self.b).forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.reopen(self.a).forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.a.get(self.fact['id']))

    def test_multiple_destinations_require_each_target(self):
        self.research.embed_current_memories()
        other = self.reopen(self.b)
        other.embed_current_memories()
        self.assertEqual(other.forget_cleanup_process()['pending'], 1)
        self.assertIsNotNone(self.a.get(self.fact['id']))
        self.reopen(self.a).forget_cleanup_process()
        self.mutate()
        self.assertEqual(other.forget_cleanup_process()['pending'], 1)
        self.assertIsNone(self.b.get(self.fact['id']))
        self.assertEqual(self.reopen(self.a).forget_cleanup_process()['pending'], 0)

    def test_unknown_legacy_does_not_become_known_via_new_materialization(self):
        self.fact = self.store.remember('Casey unbound legacy relay', 'test')
        self.a.upsert(self.fact['id'], [1, 0], {})
        self.mutate()
        self.research.embed_current_memories()
        worker = self.research.forget_cleanup_process()
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')

    def test_delete_hook_source_mutation_cannot_finish_old_generation(self):
        self.research.embed_current_memories()
        self.mutate()
        delete = self.a.delete
        def changed(key):
            delete(key)
            with self.store.transaction() as db:
                db.execute('UPDATE memories SET content=content || ? WHERE id=?', (' changed', key))
        with patch.object(self.a, 'delete', side_effect=changed):
            self.assertEqual(self.research.forget_cleanup_process()['completed'], 0)
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)

    def test_upsert_hook_source_mutation_cannot_finish_old_generation(self):
        upsert = self.a.upsert
        def changed(key, *args, **kwargs):
            upsert(key, *args, **kwargs)
            with self.store.transaction() as db:
                db.execute('UPDATE memories SET content=content || ? WHERE id=?', (' changed', key))
        with patch.object(self.a, 'upsert', side_effect=changed):
            self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)

    def test_sqlite_identity_persisted_per_table_and_not_path(self):
        ident = self.a.retention_identity()
        self.assertIsInstance(ident, str)
        self.assertNotIn(self.tmp.name, ident)
        reopened = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'), read_only=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.retention_identity(), ident)
        self.assertNotEqual(ident, self.b.retention_identity())
        other_table = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'), table='other_vectors')
        self.addCleanup(other_table.close)
        self.assertNotEqual(ident, other_table.retention_identity())

    def test_copied_UUID_at_other_destination_cannot_discharge_original(self):
        self.research.embed_current_memories()
        self.a.db.backup(self.b.db)  # Synthetic disposable clone, same persisted UUID.
        self.assertNotEqual(self.a.retention_identity(), self.b.retention_identity())
        self.mutate()
        self.assertEqual(self.reopen(self.b).forget_cleanup_process()['pending'], 1)
        self.assertIsNotNone(self.a.get(self.fact['id']))
        self.assertEqual(self.reopen(self.a).forget_cleanup_process()['pending'], 0)


    def test_legacy_read_only_and_anonymous_identity_remain_unknown(self):
        import sqlite3
        path = Path(self.tmp.name) / 'unidentified.db'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE palimpsest_vectors(key TEXT PRIMARY KEY, vector TEXT NOT NULL, metadata TEXT NOT NULL)')
        legacy = SQLiteVectorStore(str(path), read_only=True)
        self.addCleanup(legacy.close)
        before = path.read_bytes()
        self.assertIsNone(legacy.retention_identity())
        self.assertEqual(path.read_bytes(), before)
        anonymous = SQLiteVectorStore(':memory:')
        self.addCleanup(anonymous.close)
        self.assertIsNone(anonymous.retention_identity())

    def test_operator_migration_to_B_cannot_hide_destination_behind_known_A(self):
        from palimpsest.vector_migration import VectorMigration
        self.research.embed_current_memories()
        migration = VectorMigration(self.store, self.b, trusted_local=True)
        provider = provenance.StubProvider()
        generation = migration.start(migration.dry_run('stub-v1', 2), provider, approved=True)['id']
        migration.resume(generation, provider, approved=True)
        migration.commit(generation, approved=True)
        self.mutate()
        worker = self.research.forget_cleanup_process()
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertIsNotNone(self.b.get(self.fact['id']))


if __name__ == '__main__':
    unittest.main()
