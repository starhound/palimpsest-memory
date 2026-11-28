"""Issue #32: synthetic SQLite sources, fake providers, no network."""
import threading
from contextlib import closing, contextmanager
import subprocess
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

from palimpsest.research import ResearchLayer
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_migration import VectorMigration
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.identity import Identity
from tests import test_vector_provenance as provenance
from tests.retention_fixtures import remember_verified


class VectorInvalidationTests(unittest.TestCase):
    setUp = provenance.VectorProvenanceTests.setUp
    search = provenance.VectorProvenanceTests.search

    def test_cleanup_does_not_implicitly_regenerate(self):
        self.research.embed_current_memories()
        self.search()  # Warm both caches.
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))
        calls = len(self.provider.calls)
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
        self.assertEqual(len(self.provider.calls), calls)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
        rows = self.search()
        self.assertEqual(rows[0]['retrieval_method'], 'deterministic-fallback')
        self.assertEqual(len(self.provider.calls), calls)
        self.assertIsNone(self.backend.get(self.fact['id']))
        self.assertEqual(self.research.embed_current_memories()['embedded'], 1)
        self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic+vector-rerank')

    def test_partial_backend_write_direct_and_service_has_durable_retry(self):
        for via_service in (False, True):
            with self.subTest(service=via_service):
                upsert = self.backend.upsert
                def partial(*args, **kwargs):
                    upsert(*args, **kwargs)
                    raise RuntimeError('sensitive provider response must not be persisted')
                service = Service(self.store)
                service.research = self.research
                with patch.object(self.backend, 'upsert', side_effect=partial):
                    with self.assertRaises(RuntimeError):
                        if via_service:
                            service.dispatch('embed_current_memories', {'limit': 10})
                        else:
                            self.research.embed_current_memories()
                reopened = Store(Path(self.tmp.name) / 'memories.db', namespace='n', workspace='w')
                self.assertEqual(len(reopened.forget_cleanup_jobs()), 1)
                self.assertIsNotNone(self.backend.get(self.fact['id']))
                self.assertEqual(self.search()[0]['retrieval_method'], 'deterministic-fallback')
                layer = ResearchLayer(reopened)
                layer.vector_store = self.backend
                self.assertEqual(layer.forget_cleanup_process()['pending'], 0)
                self.assertIsNone(self.backend.get(self.fact['id']))

    def test_actual_overlapping_upsert_then_forget_propagates(self):
        entered, release, mutation_started, mutation_done = (threading.Event() for _ in range(4))
        errors = []
        def writer():
            try:
                store = Store(Path(self.tmp.name) / 'memories.db', namespace='n', workspace='w', initialize=False)
                layer = ResearchLayer(store)
                backend = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
                layer.vector_store = backend
                layer.vector_provider = provenance.StubProvider()
                upsert = backend.upsert
                def paused(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('test synchronization timeout')
                    return upsert(*args, **kwargs)
                with patch.object(backend, 'upsert', side_effect=paused):
                    layer.embed_current_memories()
                backend.close()
            except BaseException as exc:
                errors.append(exc)
        def forgetter():
            try:
                mutation_started.set()
                self.store.forget(self.fact['id'])
                mutation_done.set()
            except BaseException as exc:
                errors.append(exc)
        first = threading.Thread(target=writer)
        second = threading.Thread(target=forgetter)
        first.start()
        self.assertTrue(entered.wait(5))
        second.start()
        self.assertTrue(mutation_started.wait(5))
        try:
            self.assertFalse(mutation_done.wait(.1))  # Store writer fence is held.
        finally:
            release.set()
            first.join(5)
            second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(mutation_done.is_set())
        self.assertEqual(self.search(), [])
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_actual_overlapping_delete_then_update_rearms(self):
        self.research.embed_current_memories()
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))
        entered, release, updated = (threading.Event() for _ in range(3))
        errors = []
        def cleaner():
            try:
                layer = ResearchLayer(Store(Path(self.tmp.name) / 'memories.db', namespace='n', workspace='w', initialize=False))
                backend = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
                layer.vector_store = backend
                delete = backend.delete
                def paused(key):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('test synchronization timeout')
                    return delete(key)
                with patch.object(backend, 'delete', side_effect=paused):
                    layer.forget_cleanup_process()
                backend.close()
            except BaseException as exc:
                errors.append(exc)
        def updater():
            try:
                with self.store.transaction() as db:
                    db.execute('UPDATE memories SET content=? WHERE id=?', ('Casey relay concurrent update', self.fact['id']))
                updated.set()
            except BaseException as exc:
                errors.append(exc)
        first = threading.Thread(target=cleaner)
        second = threading.Thread(target=updater)
        first.start()
        self.assertTrue(entered.wait(5))
        second.start()
        try:
            self.assertFalse(updated.wait(.1))
        finally:
            release.set()
            first.join(5)
            second.join(5)
        self.assertEqual(errors, [])
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertTrue(updated.is_set())
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)

    def test_expiry_obligation_survives_early_cleanup_and_materialization(self):
        self.research.embed_current_memories()  # NEW tracked target, not legacy adoption.
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        self.research.set_retention(self.fact['id'], deadline)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 1)
        self.assertEqual(self.store.forget_cleanup_jobs(), [])  # Scheduled, not due.
        self.assertEqual(self.research.embed_current_memories()['embedded'], 1)
        self.assertIsNotNone(self.backend.get(self.fact['id']))
        migration = VectorMigration(self.store, self.backend, trusted_local=True)
        generation = migration.start(migration.dry_run('stub-v1', 2), self.provider, approved=True)['id']
        self.assertEqual(migration.resume(generation, self.provider, approved=True)['state'], 'verified')
        time.sleep(2.1)
        with self.assertRaises(ValueError):
            migration.commit(generation, approved=True)
        self.assertEqual(self.search(), [])
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        # Migration staging/snapshot retirement needs a separate reviewed policy.
        worker = self.research.forget_cleanup_process()
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_physical_delete_keeps_trusted_local_cleanup_reachable(self):
        self.research.embed_current_memories()
        with self.store.transaction() as db:
            db.execute('DELETE FROM memories WHERE id=?', (self.fact['id'],))
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
        self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_process_exit_after_backend_write_preserves_intent_direct_and_service(self):
        for via_service in (False, True):
            with self.subTest(service=via_service):
                code = f'''import os
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.research import ResearchLayer
from palimpsest.vector_store import SQLiteVectorStore
from tests.test_vector_provenance import StubProvider
store = Store({str(Path(self.tmp.name) / 'memories.db')!r}, namespace='n', workspace='w', initialize=False)
layer = ResearchLayer(store)
backend = SQLiteVectorStore({str(Path(self.tmp.name) / 'vectors.db')!r})
layer.vector_store = backend
layer.vector_provider = StubProvider()
upsert = backend.upsert
def exit_after_write(*args, **kwargs):
    upsert(*args, **kwargs)
    os._exit(77)
backend.upsert = exit_after_write
if {via_service!r}:
    service = Service(store)
    service.research = layer
    service.dispatch('embed_current_memories', {{'limit': 10}})
else:
    layer.embed_current_memories()
'''
                result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 77, result.stderr)
                self.assertIsNotNone(self.backend.get(self.fact['id']))
                self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)
                self.assertEqual(self.research.forget_cleanup_process()['pending'], 0)
                self.assertIsNone(self.backend.get(self.fact['id']))

    def test_cleanup_between_intent_commit_and_upsert_refuses_late_write(self):
        transaction = self.store.transaction
        first = True
        @contextmanager
        def raced():
            nonlocal first
            with transaction() as db:
                yield db
            if first:
                first = False
                self.research.forget_cleanup_process()
        with patch.object(self.store, 'transaction', raced):
            self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))
        self.assertEqual(self.store.forget_cleanup_jobs(), [])

    def test_stale_cleanup_batch_cannot_complete_new_generation(self):
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))
        stale = self.store.forget_cleanup_jobs()
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET content=? WHERE id=?', ('Casey relay new generation', self.fact['id']))
        with patch.object(self.store, 'forget_cleanup_jobs', return_value=stale):
            self.assertEqual(self.research.forget_cleanup_process()['completed'], 0)
        self.assertEqual(len(self.store.forget_cleanup_jobs()), 1)

    def test_mutations_rearm_same_durable_outbox(self):
        changes = [('content', 'Casey relay revised'), ('visibility', 'workspace'),
                   ('category', 'operational'), ('status', 'expired'),
                   ('preference_state', 'inactive'), ('stale_status', 'stale'),
                   ('provenance_status', 'unverified'), ('conflict_status', 'unresolved'),
                   ('owner_agent', 'other'), ('owner_deployment', 'other'),
                   ('t_valid', '2099-01-01T00:00:00Z'), ('t_invalid', '2000-01-01T00:00:00Z'),
                   ('memory_type', 'preference'), ('source', 'changed'),
                   ('support_score', 0.1), ('provenance_complete', 0)]
        for field, value in changes:
            with self.subTest(field=field):
                fact = remember_verified(self.store, 'Casey relay mutation ' + field, 'test', backend=self.backend)
                self.research.embed_current_memories()  # Durable destination before mutation.
                with self.store.transaction() as db:
                    db.execute('UPDATE memories SET ' + field + '=? WHERE id=?', (value, fact['id']))
                jobs = [j for j in self.store.forget_cleanup_jobs() if j['fact_id'] == fact['id']]
                self.assertEqual(len(jobs), 1)
                self.research.forget_cleanup_process()
                self.assertNotIn(fact['id'], [j['fact_id'] for j in self.store.forget_cleanup_jobs()])
                self.assertIsNone(self.backend.get(fact['id']))
                with self.store.transaction() as db:
                    db.execute('UPDATE memories SET content=content || ? WHERE id=?', (' revised', fact['id']))
                self.assertEqual(len([j for j in self.store.forget_cleanup_jobs() if j['fact_id'] == fact['id']]), 1)

    def test_aba_mutation_rejects_late_provider_write(self):
        def late(texts):
            with self.store.transaction() as db:
                db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))
                db.execute('UPDATE memories SET visibility=? WHERE id=?', ('global', self.fact['id']))
            return type('Batch', (), dict(vectors=[(1, 0)], model_id='stub-v1', dimension=2))()
        self.provider.hook = late
        self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))

    def test_correction_store_and_service_queue_cleanup(self):
        for service in (False, True):
            fact = remember_verified(self.store, 'Casey relay correction', 'test', backend=self.backend)
            if service:
                Service(self.store).dispatch('correct', {'id': fact['id'], 'content': 'Casey relay corrected', 'source': 'test'})
            else:
                self.store.correct(fact['id'], 'Casey relay corrected', 'test')
            self.assertIn(fact['id'], [j['fact_id'] for j in self.store.forget_cleanup_jobs()])

    def test_retention_change_during_embedding_skips_write(self):
        def late(texts):
            self.research.set_retention(self.fact['id'], '2000-01-01T00:00:00Z')
            return type('Batch', (), dict(vectors=[(1, 0)], model_id='stub-v1', dimension=2))()
        self.provider.hook = late
        self.assertEqual(self.research.embed_current_memories()['embedded'], 0)
        self.assertIsNone(self.backend.get(self.fact['id']))
        self.assertEqual(self.search(), [])

    def test_migration_detects_visibility_aba(self):
        migration = VectorMigration(self.store, self.backend, trusted_local=True)
        plan = migration.dry_run('stub-v1', 2)
        generation = migration.start(plan, self.provider, approved=True)['id']
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('workspace', self.fact['id']))
            db.execute('UPDATE memories SET visibility=? WHERE id=?', ('global', self.fact['id']))
        with self.assertRaises(ValueError):
            migration.resume(generation, self.provider, approved=True)
        self.assertEqual(migration.status(generation)['state'], 'invalidated')
        self.assertIsNone(self.backend.db.execute('SELECT 1 FROM sqlite_master WHERE name=?',
                                                  ('pm_stage_' + generation,)).fetchone())

    def test_mutation_outbox_rollback(self):
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as db:
                db.execute('UPDATE memories SET content=? WHERE id=?', ('rolled back', self.fact['id']))
                raise RuntimeError('abort')
        self.assertEqual(self.store.forget_cleanup_jobs(), [])


    def test_public_materialization_does_not_send_other_principals_private_content(self):
        private = self.store.remember('Synthetic private payload not for another agent', 'test',
                                      visibility='private', owner_agent='owner', owner_deployment='d')
        service = Service(self.store)
        service.research = self.research
        service.dispatch('embed_current_memories', {'limit': 10}, principal=Identity('other', 'd', 'w'))
        self.assertIsNone(self.backend.get(private['id']))
        self.assertNotIn(private['content'], [text for batch in self.provider.calls for text in batch])

    def test_direct_and_service_preference_and_working_expiry_queue_cleanup(self):
        service = Service(self.store)
        service.research = self.research
        for via_service in (False, True):
            preference = remember_verified(self.store, 'Casey relay preferred protocol', 'test', memory_type='preference', backend=self.backend)
            working = self.store.working_memory_add('synthetic-session', 'Casey relay session note')
            self.research.embed_current_memories()  # Track both before expiry.
            if via_service:
                service.dispatch('preference_expire', {'id': preference['id']})
                service.dispatch('working_memory_clear', {'session_id': 'synthetic-session'})
            else:
                self.store.preference_expire(preference['id'])
                self.store.working_memory_clear('synthetic-session')
            ids = {j['fact_id'] for j in self.store.forget_cleanup_jobs()}
            self.assertTrue({preference['id'], working['id']} <= ids)
            self.research.forget_cleanup_process()
            self.assertIsNone(self.backend.get(preference['id']))
            self.assertIsNone(self.backend.get(working['id']))

    def test_scope_moves_leave_durable_cleanup_in_destination_scope(self):
        for field in ('namespace', 'workspace'):
            fact = remember_verified(self.store, 'Casey relay scope move', 'test', backend=self.backend)
            self.research.embed_current_memories()  # Track before the scope move.
            with self.store.transaction() as db:
                db.execute('UPDATE memories SET ' + field + '=? WHERE id=?', ('destination', fact['id']))
            other = Store(Path(self.tmp.name) / 'memories.db',
                          namespace='destination' if field == 'namespace' else 'n',
                          workspace='destination' if field == 'workspace' else 'w')
            layer = ResearchLayer(other)
            layer.vector_store = self.backend
            self.assertIn(fact['id'], [j['fact_id'] for j in other.forget_cleanup_jobs()])
            layer.forget_cleanup_process()
            self.assertIsNone(self.backend.get(fact['id']))

    def test_expiry_during_slow_ranking_is_rechecked_before_return(self):
        self.research.embed_current_memories()  # Establish known coverage first.
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
        self.research.set_retention(self.fact['id'], deadline)
        self.research.embed_current_memories()
        def slow(texts):
            time.sleep(1.1)
            return type('Batch', (), dict(vectors=[(1, 0)], model_id='stub-v1', dimension=2))()
        self.provider.hook = slow
        self.assertEqual(self.search(), [])
        self.assertEqual(self.research.embed_current_memories(dry_run=True)['eligible'], 0)

    def test_service_materialization_replay_is_actor_bound_without_provider_reexecution(self):
        from contracts.operations import IdempotencyConflict
        service = Service(self.store)
        service.research = self.research
        args = {'limit': 10, 'request_id': 'synthetic-vector-request'}
        owner = Identity('owner', 'd', 'w')
        first = service.dispatch('embed_current_memories', args, principal=owner)
        calls = len(self.provider.calls)
        self.assertEqual(service.dispatch('embed_current_memories', args, principal=owner), first)
        with self.assertRaises(IdempotencyConflict):
            service.dispatch('embed_current_memories', args, principal=Identity('other', 'd', 'w'))
        self.assertEqual(len(self.provider.calls), calls)

    def test_migration_refuses_unfenced_legacy_source_without_upgrading_it(self):
        path = Path(self.tmp.name) / 'unfenced.db'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE memories(id TEXT PRIMARY KEY)')
            before = db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall()
        source_bytes = path.read_bytes()
        backend_before = '\n'.join(self.backend.db.iterdump())
        # Admission now fails before a migration handle or dry-run can exist.
        # Keep the whole construction path inside the expected-refusal boundary.
        with self.assertRaisesRegex(ValueError, 'separately authorized|source compatibility'):
            legacy = Store(path, namespace='n', workspace='w', initialize=False, read_only=True)
            migration = VectorMigration(legacy, self.backend, trusted_local=True)
            migration.dry_run('stub-v1', 2)
        self.assertEqual(path.read_bytes(), source_bytes)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall(), before)
        self.assertEqual('\n'.join(self.backend.db.iterdump()), backend_before)
        self.assertEqual(self.provider.calls, [])

    def test_nested_materialization_refused_before_provider_or_backend(self):
        with self.store.transaction():
            with self.assertRaisesRegex(ValueError, 'own durable'):
                self.research.embed_current_memories()
        self.assertEqual(self.provider.calls, [])
        self.assertIsNone(self.backend.get(self.fact['id']))


if __name__ == '__main__':
    unittest.main()
