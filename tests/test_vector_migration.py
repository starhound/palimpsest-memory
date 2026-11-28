"""Issue #31: disposable databases and fake providers; loopback HTTP only."""
import contextlib
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from palimpsest.embedding_provider import EmbeddingBatch
from palimpsest.store import Store
from palimpsest.vector_adapters import RemoteVectorAdapter
from palimpsest.vector_identity import identity
from palimpsest.vector_migration import VectorMigration, main
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import remember_verified


class FakeProvider:
    model_id = 'synthetic-target-v2'

    def __init__(self):
        self.calls = []
        self.hook = None

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.hook:
            self.hook(texts)
        return EmbeddingBatch(self.model_id, 2, tuple((1., 0.) for _ in texts))


class VectorMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = str(Path(self.tmp.name) / 'synthetic-source.db')
        self.vectors = str(Path(self.tmp.name) / 'synthetic-vectors.db')
        self.store = Store(self.source, namespace='synthetic-n', workspace='synthetic-w')
        self.backend = SQLiteVectorStore(self.vectors)
        self.addCleanup(self.backend.close)
        self.m = VectorMigration(self.store, self.backend, trusted_local=True)
        self.provider = FakeProvider()
        self.a = remember_verified(self.store, 'synthetic amber relay', 'test')
        self.b = remember_verified(self.store, 'synthetic blue relay', 'test')
        self.backend.upsert(self.a['id'], [0, 1], {'model_id': 'legacy'})

    def plan(self):
        return self.m.dry_run(self.provider.model_id, 2)

    def start(self):
        return self.m.start(self.plan(), self.provider, approved=True)['id']

    def finish(self, generation):
        while self.m.status(generation)['state'] == 'staging':
            self.m.resume(generation, self.provider, approved=True, batch_size=1)

    def snapshot(self):
        return self.backend.db.execute('SELECT * FROM palimpsest_vectors ORDER BY key').fetchall()

    def reopen(self):
        backend = SQLiteVectorStore(self.vectors)
        self.addCleanup(backend.close)
        return VectorMigration(Store(self.source, namespace='synthetic-n', workspace='synthetic-w',
                                     initialize=False), backend, trusted_local=True)

    def test_dry_run_counts_no_writes_or_provider_and_cli_read_only(self):
        self.store.remember('synthetic secret', 'test', category='secret')
        self.store.remember('synthetic private', 'test', visibility='private', owner_agent='a', owner_deployment='d')
        self.backend.upsert(self.b['id'], [1, 0], identity(self.b, self.provider.model_id, 2))
        before = self.snapshot()
        changes = self.backend.db.total_changes
        schema = self.backend.db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall()
        plan = self.plan()
        self.assertEqual([plan[k] for k in ('eligible', 'skipped', 'incompatible', 'missing', 'compatible')],
                         [2, 2, 1, 0, 1])
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.backend.db.total_changes, changes)
        self.assertEqual(self.backend.db.execute('SELECT sql FROM sqlite_master ORDER BY name').fetchall(), schema)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main(['dry-run', '--source-db', self.source, '--vector-db', self.vectors,
                  '--namespace', 'synthetic-n', '--workspace', 'synthetic-w',
                  '--model', self.provider.model_id, '--dimension', '2'])
        self.assertEqual(json.loads(out.getvalue()), plan)
        ro = SQLiteVectorStore(self.vectors, read_only=True)
        self.addCleanup(ro.close)
        with self.assertRaises(sqlite3.OperationalError):
            ro.upsert('x', [1, 0])

    def test_staging_restart_commit_and_exact_legacy_rollback(self):
        before = self.snapshot()
        generation = self.start()
        self.assertEqual(self.provider.calls, [['palimpsest vector migration preflight']])
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        self.assertEqual(self.m.status(generation)['cursor'], 1)
        self.assertEqual(self.snapshot(), before)
        reopened = self.reopen()
        result = reopened.resume(generation, self.provider, approved=True, batch_size=1)
        self.assertEqual((result['state'], result['cursor']), ('verified', 2))
        self.assertEqual(self.snapshot(), before)
        result = reopened.commit(generation, approved=True)
        self.assertEqual(result['state'], 'committed')
        for fact in (self.a, self.b):
            self.assertEqual(self.backend.get(fact['id'])[1], identity(fact, self.provider.model_id, 2))
        self.assertEqual(self.reopen().status(generation)['active_digest'], result['active_digest'])
        self.assertEqual(reopened.rollback(generation, approved=True)['state'], 'rolled_back')
        self.assertEqual(self.snapshot(), before)

    def test_aborted_staging_and_failed_preflight_no_active_writes(self):
        plan = self.plan()
        before = self.snapshot()
        with patch.object(self.provider, 'embed', side_effect=RuntimeError('fake unavailable')):
            with self.assertRaises(RuntimeError):
                self.m.start(plan, self.provider, approved=True)
        self.assertIsNone(self.backend.db.execute("SELECT name FROM sqlite_master WHERE name='palimpsest_vector_migrations'").fetchone())
        generation = self.start()
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        self.m.rollback(generation, approved=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.m.status(generation)['state'], 'rolled_back')
        self.start()  # Abort releases the single outstanding scope reservation.

    def test_stale_plan_changed_source_forget_and_late_provider_reply(self):
        for field, value in [('content', 'synthetic changed'), ('visibility', 'private'),
                             ('workspace', 'other'), ('stale_status', 'stale'),
                             ('provenance_complete', 0), ('support_score', 0)]:
            with self.subTest(field=field):
                plan = self.plan()
                with self.store._connection(write=True) as db:
                    old = db.execute('SELECT '+field+' FROM memories WHERE id=?', (self.a['id'],)).fetchone()[0]
                    db.execute('UPDATE memories SET '+field+'=? WHERE id=?', (value, self.a['id']))
                with self.assertRaises(ValueError):
                    self.m.start(plan, self.provider, approved=True)
                with self.store._connection(write=True) as db:
                    db.execute('UPDATE memories SET '+field+'=? WHERE id=?', (old, self.a['id']))
        generation = self.start()
        before = self.snapshot()
        def forget(texts):
            if texts != ['palimpsest vector migration preflight']:
                self.store.forget(self.a['id'])
        self.provider.hook = forget
        with self.assertRaisesRegex(ValueError, 'source/forget'):
            self.m.resume(generation, self.provider, approved=True)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.m.status(generation)['cursor'], 0)
        self.m.rollback(generation, approved=True)

    def test_forget_after_verify_blocks_commit_and_rollback_does_not_resurrect(self):
        generation = self.start()
        self.finish(generation)
        self.store.forget(self.a['id'])
        self.backend.delete(self.a['id'])
        with self.assertRaisesRegex(ValueError, 'source/forget'):
            self.m.commit(generation, approved=True)
        self.m.rollback(generation, approved=True)
        self.assertIsNone(self.backend.get(self.a['id']))

    def test_forget_after_commit_refuses_restore(self):
        generation = self.start()
        self.finish(generation)
        self.m.commit(generation, approved=True)
        self.store.forget(self.a['id'])
        self.backend.delete(self.a['id'])
        with self.assertRaisesRegex(ValueError, 'source/forget'):
            self.m.rollback(generation, approved=True)
        self.assertIsNone(self.backend.get(self.a['id']))

    def test_changed_active_and_corrupt_stage_rejected(self):
        generation = self.start()
        self.finish(generation)
        self.backend.db.execute(f'UPDATE pm_stage_{generation} SET vector=? WHERE key=?', ('[0,0]', self.a['id']))
        self.backend.db.commit()
        with self.assertRaisesRegex(ValueError, 'verification'):
            self.m.commit(generation, approved=True)
        self.m.rollback(generation, approved=True)
        generation = self.start()
        self.finish(generation)
        self.backend.upsert(self.a['id'], [1, 0], {'model_id': 'concurrent'})
        with self.assertRaisesRegex(ValueError, 'active vectors changed'):
            self.m.commit(generation, approved=True)
        self.m.rollback(generation, approved=True)
        generation = self.start()
        self.finish(generation)
        self.m.commit(generation, approved=True)
        self.backend.upsert(self.a['id'], [0, 1], {'model_id': 'concurrent'})
        with self.assertRaisesRegex(ValueError, 'active generation changed'):
            self.m.rollback(generation, approved=True)

    def test_authorization_model_dimension_policy_scope_and_replay(self):
        with self.assertRaises(PermissionError):
            VectorMigration(self.store, self.backend)
        with self.assertRaisesRegex(ValueError, 'SQLiteVectorStore only'):
            VectorMigration(self.store, RemoteVectorAdapter('http://127.0.0.1:9'), trusted_local=True)
        for dim in (0, True, -1):
            with self.assertRaises(ValueError):
                self.m.dry_run('target', dim)
        with self.assertRaises(PermissionError):
            self.m.start(self.plan(), self.provider)
        plan = self.plan()
        for key, value in [('dimension', 3), ('model_id', 'wrong'), ('generation_policy', 'future'),
                           ('workspace', 'other'), ('plan_id', '0'*64)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.m.start(dict(plan, **{key: value}), self.provider, approved=True)
        generation = self.start()
        other = Store(self.source, namespace='synthetic-n', workspace='other', initialize=False)
        wrong = VectorMigration(other, self.backend, trusted_local=True)
        with self.assertRaisesRegex(ValueError, 'scope/configuration'):
            wrong.status(generation)
        for operation in (self.m.commit, self.m.rollback):
            with self.assertRaises(PermissionError):
                operation(generation)
        with self.assertRaises(ValueError):
            self.m.commit(generation, approved=True)
        self.finish(generation)
        self.m.commit(generation, approved=True)
        with self.assertRaises(ValueError):
            self.m.commit(generation, approved=True)
        with self.assertRaises(ValueError):
            self.m.resume(generation, self.provider, approved=True)
        self.m.rollback(generation, approved=True)
        with self.assertRaises(ValueError):
            self.m.rollback(generation, approved=True)

    def test_bad_batches_write_neither_cursor_nor_active(self):
        generation = self.start()
        before = self.snapshot()
        for batch in (EmbeddingBatch(self.provider.model_id, 2, ((0, 0), (1, 0))),
                      EmbeddingBatch('wrong', 2, ((1, 0), (1, 0))),
                      EmbeddingBatch(self.provider.model_id, 3, ((1, 0, 0), (1, 0, 0))),
                      EmbeddingBatch(self.provider.model_id, 2, ((1, 0),)),
                      EmbeddingBatch(self.provider.model_id, 2, ((float('nan'), 1), (1, 0)))):
            original = self.provider.embed
            def embed(texts):
                return original(texts) if texts == ['palimpsest vector migration preflight'] else batch
            with patch.object(self.provider, 'embed', side_effect=embed), self.assertRaises(ValueError):
                self.m.resume(generation, self.provider, approved=True)
            self.assertEqual(self.m.status(generation)['cursor'], 0)
            self.assertEqual(self.snapshot(), before)

    def test_concurrent_scope_start_and_cursor_cas(self):
        generation = self.start()
        with self.assertRaises(sqlite3.IntegrityError):
            self.start()
        nested = False
        def advance(texts):
            nonlocal nested
            if texts != ['palimpsest vector migration preflight'] and not nested:
                nested = True
                other = self.reopen()
                other.resume(generation, FakeProvider(), approved=True, batch_size=1)
        self.provider.hook = advance
        with self.assertRaisesRegex(ValueError, 'concurrent migration progress'):
            self.m.resume(generation, self.provider, approved=True, batch_size=1)
        self.assertEqual(self.m.status(generation)['cursor'], 1)
        self.assertEqual(self.backend.get(self.a['id'])[1], {'model_id': 'legacy'})

    def test_other_scopes_unchanged_and_expiry_invalidates(self):
        other = Store(self.source, namespace='other', workspace='synthetic-w', initialize=False)
        fact = remember_verified(other, 'synthetic other scope', 'test')
        self.backend.upsert(fact['id'], [0, 1], {'model_id': 'other'})
        raw = self.backend.get(fact['id'])
        generation = self.start()
        self.finish(generation)
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO retention VALUES(?,?,?)', (self.a['id'], '2000-01-01', 'synthetic'))
        with self.assertRaisesRegex(ValueError, 'source/forget'):
            self.m.commit(generation, approved=True)
        self.m.rollback(generation, approved=True)
        self.assertEqual(self.backend.get(fact['id']), raw)

    def test_process_crash_atomic_commit_and_recovery_evidence(self):
        generation = self.start()
        self.finish(generation)
        before = self.snapshot()
        script = '''
import os, sys
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.vector_migration import VectorMigration
s=Store(sys.argv[1],namespace='synthetic-n',workspace='synthetic-w',initialize=False)
b=SQLiteVectorStore(sys.argv[2])
m=VectorMigration(s,b,trusted_local=True)
if sys.argv[4]=='during':
    original=b.upsert
    def crash(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(71)
    b.upsert=crash
m.commit(sys.argv[3],approved=True)
os._exit(72)
'''
        for point, code in [('during', 71), ('after', 72)]:
            process = subprocess.run([sys.executable, '-c', script, self.source, self.vectors, generation, point],
                                     env=dict(os.environ), timeout=15, capture_output=True, text=True)
            self.assertEqual(process.returncode, code, process.stderr)
            recovered = self.reopen()
            status = recovered.status(generation)
            if point == 'during':
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(status['state'], 'verified')
                self.assertIsNone(status['active_digest'])
            else:
                self.assertEqual(status['state'], 'committed')
                self.assertIsNotNone(status['active_digest'])
                recovered.rollback(generation, approved=True)
                self.assertEqual(self.snapshot(), before)

    def test_transaction_baseexception_rolls_back(self):
        before = self.snapshot()
        with self.assertRaises(KeyboardInterrupt):
            with self.backend.transaction():
                self.backend.upsert('synthetic-interrupt', [1, 0])
                raise KeyboardInterrupt()
        self.assertEqual(self.snapshot(), before)

    def test_source_invalidation_is_durable_even_if_content_restored(self):
        generation = self.start()
        self.m.resume(generation, self.provider, approved=True, batch_size=1)
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET content=? WHERE id=?', ('synthetic changed', self.a['id']))
        with self.assertRaisesRegex(ValueError, 'source/forget'):
            self.m.resume(generation, self.provider, approved=True)
        self.assertEqual(self.reopen().status(generation)['state'], 'invalidated')
        self.assertIsNone(self.backend.db.execute('SELECT name FROM sqlite_master WHERE name=?',
                                                 ('pm_stage_' + generation,)).fetchone())
        with self.store._connection(write=True) as db:
            db.execute('UPDATE memories SET content=? WHERE id=?', (self.a['content'], self.a['id']))
        with self.assertRaises(ValueError):
            self.m.resume(generation, self.provider, approved=True)
        self.m.rollback(generation, approved=True)
        self.start()

    def test_generation_head_prevents_identical_content_aba_and_out_of_order_rollback(self):
        before = self.snapshot()
        first = self.start()
        self.finish(first)
        self.m.commit(first, approved=True)
        second = self.start()
        self.finish(second)
        self.m.commit(second, approved=True)
        # Identical target bytes still represent a different explicit activation.
        with self.assertRaisesRegex(ValueError, 'active generation changed'):
            self.m.rollback(first, approved=True)
        self.m.rollback(second, approved=True)
        self.m.rollback(first, approved=True)
        self.assertEqual(self.snapshot(), before)

    def test_same_file_native_and_malformed_generation_refused(self):
        same = SQLiteVectorStore(self.source)
        self.addCleanup(same.close)
        with self.assertRaisesRegex(ValueError, 'separate file-backed'):
            VectorMigration(self.store, same, trusted_local=True)
        alias = str(Path(self.tmp.name) / 'source-hardlink.db')
        os.link(self.source, alias)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(['start', '--source-db', self.source, '--vector-db', alias,
                  '--namespace', 'synthetic-n', '--workspace', 'synthetic-w',
                  '--approve-data-writes'])
        self.backend.db.execute('PRAGMA synchronous=OFF')
        with self.assertRaisesRegex(ValueError, 'crash-recovery'):
            VectorMigration(self.store, self.backend, trusted_local=True)
        self.backend.db.execute('PRAGMA synchronous=FULL')
        with self.assertRaisesRegex(ValueError, 'authoritative local'):
            VectorMigration(object(), self.backend, trusted_local=True)
        for generation in (None, '', '../bad', 'f'*31, 'G'*32, '0'*32):
            with self.assertRaises(ValueError):
                self.m.status(generation)

    def test_provider_switch_mid_batch_refused(self):
        generation = self.start()
        before = self.snapshot()
        def switch(texts):
            if texts != ['palimpsest vector migration preflight']:
                self.provider.model_id = 'switched'
        self.provider.hook = switch
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            self.m.resume(generation, self.provider, approved=True)
        self.assertEqual(self.m.status(generation)['cursor'], 0)
        self.assertEqual(self.snapshot(), before)

    def test_empty_scope_and_missing_rows_inventory(self):
        self.assertEqual(self.plan()['missing'], 1)
        other = Store(self.source, namespace='empty', workspace='empty', initialize=False)
        m = VectorMigration(other, self.backend, trusted_local=True)
        p = m.dry_run(self.provider.model_id, 2)
        self.assertEqual([p[k] for k in ('eligible', 'skipped', 'incompatible', 'missing')], [0, 0, 0, 0])
        before = self.snapshot()
        generation = m.start(p, self.provider, approved=True)['id']
        self.assertEqual(m.resume(generation, self.provider, approved=True)['state'], 'verified')
        m.commit(generation, approved=True)
        m.rollback(generation, approved=True)
        self.assertEqual(self.snapshot(), before)

    def test_real_worker_overlap_refuses_cursor_replay(self):
        generation = self.start()
        script = '''
import sys
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.vector_migration import VectorMigration
from tests.test_vector_migration import FakeProvider
s=Store(sys.argv[1],namespace='synthetic-n',workspace='synthetic-w',initialize=False)
b=SQLiteVectorStore(sys.argv[2])
m=VectorMigration(s,b,trusted_local=True)
m.resume(sys.argv[3],FakeProvider(),approved=True,batch_size=1)
'''
        nested = False
        def overlap(texts):
            nonlocal nested
            if texts != ['palimpsest vector migration preflight'] and not nested:
                nested = True
                p = subprocess.run([sys.executable, '-c', script, self.source, self.vectors, generation],
                                   timeout=15, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr)
        self.provider.hook = overlap
        with self.assertRaisesRegex(ValueError, 'concurrent migration progress'):
            self.m.resume(generation, self.provider, approved=True, batch_size=1)
        self.assertEqual(self.m.status(generation)['cursor'], 1)

    def test_process_crash_staging_cursor_and_rollback_are_atomic(self):
        generation = self.start()
        before = self.snapshot()
        script = '''
import os, sys
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from palimpsest.vector_migration import VectorMigration
from tests.test_vector_migration import FakeProvider
s=Store(sys.argv[1],namespace='synthetic-n',workspace='synthetic-w',initialize=False)
b=SQLiteVectorStore(sys.argv[2])
m=VectorMigration(s,b,trusted_local=True)
if sys.argv[4]=='during-stage':
    original=SQLiteVectorStore.upsert
    def crash(self,*args,**kwargs):
        original(self,*args,**kwargs)
        os._exit(73)
    SQLiteVectorStore.upsert=crash
    m.resume(sys.argv[3],FakeProvider(),approved=True,batch_size=1)
elif sys.argv[4]=='after-stage':
    m.resume(sys.argv[3],FakeProvider(),approved=True,batch_size=1)
    os._exit(74)
else:
    original=b.delete
    def crash(*args,**kwargs):
        original(*args,**kwargs)
        os._exit(75)
    b.delete=crash
    m.rollback(sys.argv[3],approved=True)
'''
        for point, code, cursor in [('during-stage', 73, 0), ('after-stage', 74, 1)]:
            p = subprocess.run([sys.executable, '-c', script, self.source, self.vectors, generation, point],
                               timeout=15, capture_output=True, text=True)
            self.assertEqual(p.returncode, code, p.stderr)
            self.assertEqual(self.reopen().status(generation)['cursor'], cursor)
            self.assertEqual(self.snapshot(), before)
        self.finish(generation)
        self.m.commit(generation, approved=True)
        committed = self.snapshot()
        p = subprocess.run([sys.executable, '-c', script, self.source, self.vectors, generation, 'rollback'],
                           timeout=15, capture_output=True, text=True)
        self.assertEqual(p.returncode, 75, p.stderr)
        self.assertEqual(self.reopen().status(generation)['state'], 'committed')
        self.assertEqual(self.snapshot(), committed)
        self.m.rollback(generation, approved=True)
        self.assertEqual(self.snapshot(), before)

    def test_public_cli_lifecycle_with_authenticated_fake_loopback_endpoint(self):
        requests = []
        model = self.provider.model_id
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, self.headers.get('Authorization'), payload))
                body = json.dumps({'model': model, 'data': [
                    {'index': i, 'embedding': [1, 0]} for i, _ in enumerate(payload['input'])]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        common = ['--source-db', self.source, '--vector-db', self.vectors,
                  '--namespace', 'synthetic-n', '--workspace', 'synthetic-w']
        provider = ['--model', model, '--dimension', '2', '--provider-url',
                    'http://127.0.0.1:' + str(server.server_port)]
        def invoke(action, extras):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                main([action, *common, *extras])
            return json.loads(out.getvalue())
        with patch.dict(os.environ, {'REMOTE_GPU_API_KEY': 'synthetic-test-key',
                                     'REMOTE_GPU_EMBEDDING_URL': 'http://invalid.invalid',
                                     'PALIMPSEST_EMBEDDING_ENABLED': '1'}):
            before = self.snapshot()
            plan = invoke('dry-run', provider)
            self.assertEqual(requests, [])
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                invoke('start', [*provider, '--plan-id', plan['plan_id']])
            self.assertEqual(requests, [])
            start = invoke('start', [*provider, '--plan-id', plan['plan_id'], '--approve-data-writes'])
            generation = start['id']
            binding = ['--generation', generation, '--approve-data-writes']
            self.assertEqual(invoke('resume', [*provider, *binding])['state'], 'verified')
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(invoke('commit', binding)['active_matches'])
            self.assertEqual(invoke('status', ['--generation', generation])['active_generation'], generation)
            self.assertEqual(invoke('rollback', binding)['state'], 'rolled_back')
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(path == '/embeddings' and auth == 'Bearer synthetic-test-key'
                            and payload['model'] == model for path, auth, payload in requests))

    def test_bounded_scope_and_missing_files_do_not_create_partial_plan(self):
        with patch('palimpsest.vector_migration.MAX_ROWS', 1), self.assertRaisesRegex(ValueError, 'no partial plan'):
            self.plan()
        missing = str(Path(self.tmp.name) / 'must-not-create.db')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(['dry-run', '--source-db', self.source, '--vector-db', missing,
                  '--namespace', 'synthetic-n', '--workspace', 'synthetic-w',
                  '--model', self.provider.model_id, '--dimension', '2'])
        self.assertFalse(Path(missing).exists())


if __name__ == '__main__':
    unittest.main()