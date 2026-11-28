"""Issue #9: public lifecycle chains, with isolated synthetic databases only."""
import json
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from contracts.operations import IdempotencyConflict
from palimpsest.extension_migrations import ExtensionCompatibilityError
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import repair_verified


@contextlib.contextmanager
def inject_gist_cleanup_failure(store, message):
    """Connection-local fault: any gist delete on a write connection opened
    while active aborts with ``message``.

    A persistent CREATE TRIGGER is an unknown main-schema object, which
    Service.dispatch extension admission refuses fail-closed before any
    forget write, so it never reaches the rollback path under test. A TEMP
    trigger exists only on the connection that creates it, after admission
    has validated the main schema: the fault dies with the connection and
    leaves no object behind in store state.
    """
    original = store._connection

    @contextlib.contextmanager
    def faulted(write=False):
        with original(write=write) as db:
            if write:
                db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS fail_gist
                    BEFORE DELETE ON gists
                    BEGIN SELECT RAISE(ABORT, '{message}'); END""")
            yield db

    with patch.object(store, '_connection', faulted):
        yield


class CascadeForgetTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0', 'PALIMPSEST_LANGFUSE_ENABLED': '0', 'PALIMPSEST_MEMORY_BACKEND': 'deterministic'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.store = Store(self.path, namespace='forget-test', workspace='w')
        self.service = Service(self.store)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.vectors = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
        self.addCleanup(self.vectors.close)
        self.service.research.vector_store = self.vectors

    def remember(self, content='Orion timeout is 30 seconds', **kw):
        row = self.service.dispatch('remember', dict(content=content, source='user', **kw), principal=self.owner)
        return repair_verified(self.service, row, self.owner, backend=self.vectors)

    def track(self):
        from tests.test_vector_provenance import StubProvider
        self.service.research.vector_provider = StubProvider()
        self.service.research.embed_current_memories(principal=self.owner)
        self.service.research.vector_provider = None

    def chain(self, tracked=False):
        old = self.remember()
        if tracked:
            self.track()
        gist = self.service.dispatch('consolidate', {'fact_ids': [old['id']]}, principal=self.owner)['gist']
        gist = repair_verified(self.service, gist, self.owner, backend=self.vectors)
        if tracked:
            self.track()
        leaf = self.service.dispatch('correct', dict(id=old['id'], content='Orion timeout is 45 seconds', source='user', request_id='correct'), principal=self.owner)
        if tracked:
            self.track()
        second = self.service.dispatch('consolidate', {'fact_ids': [gist['id']]}, principal=self.owner)['gist']
        second = repair_verified(self.service, second, self.owner, backend=self.vectors)
        if tracked:
            self.track()
        return old, leaf, gist, second

    def assert_no_recall(self):
        for op in ('search', 'search_hybrid', 'embedding_search'):
            for prefetch in (False, True):
                self.assertEqual(self.service.dispatch(op, {'query': 'Orion timeout', 'prefetch': prefetch}, principal=self.owner)['results'], [])
        self.assertEqual(self.service.dispatch('context_packet', {'query': 'Orion timeout'}, principal=self.owner)['items'], [])

    def test_public_chain_partial_failure_restart_retry_and_audit_retention(self):
        chain = self.chain(tracked=True)  # NEW tracked destinations before mutations.
        ids = {r['id'] for r in chain}
        evidence = self.service.dispatch('evidence_append', {'content': 'Retained original evidence', 'source': 'user', 'memory_ids': [chain[0]['id']]})

        result = self.service.dispatch('forget', {'id': chain[1]['id'], 'request_id': 'forget'}, principal=self.owner)
        self.assertEqual(set(result['affected_ids']), ids)
        with patch.object(self.vectors, 'delete', side_effect=RuntimeError('private error content')):
            failed = self.service.dispatch('forget_cleanup_process', {'limit': 2}, principal=self.owner)
        self.assertEqual((failed['attempted'], failed['failed'], failed['pending']), (2, 2, 4))
        self.assert_no_recall()
        self.service = Service(Store(self.path, namespace='forget-test', workspace='w'))
        self.service.research.vector_store = self.vectors
        retried = self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        self.assertEqual((retried['completed'], retried['pending']), (4, 0))
        self.assertTrue(all(self.vectors.get(i) is None for i in ids))
        self.assert_no_recall()
        self.assertEqual(self.service.dispatch('forget', {'id': chain[1]['id'], 'request_id': 'forget'}, principal=self.owner), result)
        self.assertEqual(self.service.dispatch('evidence_verify', {})['valid'], True)
        self.assertEqual(self.service.dispatch('evidence_list', {})['results'][0]['id'], evidence['id'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM correction_events').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM memory_fts').fetchone()[0], 0)
            event = dict(db.execute('SELECT * FROM forget_events').fetchone())
            self.assertNotIn('Orion', json.dumps(event))
            self.assertNotIn('private error', json.dumps([dict(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs')]))
        with self.store._connection(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('DELETE FROM forget_events')

    def test_direct_store_and_service_replay_share_one_result_and_authorization(self):
        row = self.remember(visibility='private')
        args = dict(id=row['id'], request_id='direct-first')
        first = self.store.forget(**args, principal=self.owner)
        self.assertEqual(self.service.dispatch('forget', args, principal=self.owner), first)
        with self.assertRaises(ValueError):
            self.service.dispatch('forget', args, principal=self.other)
        row2 = self.remember('Orion second fact', visibility='private')
        args2 = dict(id=row2['id'], request_id='service-first')
        second = self.service.dispatch('forget', args2, principal=self.owner)
        self.assertEqual(self.store.forget(**args2, principal=self.owner), second)
        with self.assertRaises(IdempotencyConflict):
            self.store.forget(row['id'], request_id='service-first', principal=self.owner)

    def test_forget_without_service_initialization_and_cleanup_scope(self):
        direct = Store(Path(self.tmp.name) / 'bare.db', namespace='n', workspace='w')
        row = direct.remember('Bare fact', 'user')
        self.assertEqual(direct.forget(row['id'])['status'], 'deleted')
        row = self.remember()
        self.store.forget(row['id'], principal=self.owner)
        other = Service(Store(self.path, namespace='different', workspace='w'))
        other.research.vector_store = self.vectors
        self.assertEqual(other.dispatch('forget_cleanup_process', {})['attempted'], 0)

    def test_local_cleanup_failure_rolls_back_everything(self):
        chain = self.chain()
        with self.store._connection() as db:
            prior_jobs = [tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')]
        with inject_gist_cleanup_failure(self.store, 'cleanup failed'):
            with self.assertRaisesRegex(Exception, 'cleanup failed'):
                self.service.dispatch('forget', {'id': chain[0]['id'], 'request_id': 'rollback'}, principal=self.owner)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')], prior_jobs)
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE request_id='rollback'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='fail_gist'").fetchone())
        self.assertTrue(self.store.search('Orion timeout'))
        # Recovery needs no cleanup: the same forget succeeds once the fault is gone.
        self.assertEqual(self.service.dispatch('forget', {'id': chain[0]['id'], 'request_id': 'rollback'}, principal=self.owner)['status'], 'deleted')

    def test_unknown_persistent_trigger_is_refused_by_admission_before_any_write(self):
        chain = self.chain()
        with self.store._connection() as db:
            prior_jobs = [tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')]
            prior_rows = [tuple(r) for r in db.execute('SELECT id,status,superseded_by FROM memories ORDER BY id')]
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER unknown_persistent_trigger BEFORE DELETE ON gists BEGIN SELECT RAISE(ABORT,'cleanup failed'); END")
        with self.assertRaises(ExtensionCompatibilityError):
            self.service.dispatch('forget', {'id': chain[0]['id'], 'request_id': 'refused'}, principal=self.owner)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')], prior_jobs)
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE request_id='refused'").fetchone())
            self.assertEqual([tuple(r) for r in db.execute('SELECT id,status,superseded_by FROM memories ORDER BY id')], prior_rows)

    def test_no_resurrection_via_replayed_correction_or_consolidation(self):
        old, leaf, gist, second = self.chain()
        self.store.forget(old['id'], principal=self.owner)
        # Replaying a historical write must not deliver its old content again.
        replay = self.service.dispatch('correct', dict(id=old['id'], content='Orion timeout is 45 seconds', source='user', request_id='correct'), principal=self.owner)
        self.assertNotIn('content', replay)
        for row in (old, leaf, gist, second):
            with self.assertRaises(ValueError):
                self.service.dispatch('consolidate', {'fact_ids': [row['id']]}, principal=self.owner)
            self.assertEqual(self.service.dispatch('inspect_context', {'fact_id': row['id']}, principal=self.owner)['facts'], [])
        self.assert_no_recall()

    def test_private_summary_context_and_cleanup_do_not_cross_principals(self):
        private = self.remember(visibility='private')
        with self.assertRaises(ValueError):
            self.service.dispatch('consolidate', {'fact_ids': [private['id']]}, principal=self.other)
        gist = self.service.dispatch('consolidate', {'fact_ids': [private['id']]}, principal=self.owner)['gist']
        self.assertEqual(gist['visibility'], 'private')
        self.assertEqual(self.service.dispatch('context_packet', {'query': 'Orion timeout'}, principal=self.other)['items'], [])
        with self.assertRaises(ValueError):
            self.service.dispatch('inspect_context', {'fact_id': private['id']}, principal=self.other)
        self.store.forget(private['id'], principal=self.owner)
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.other)['attempted'], 0)

    def test_public_mcp_forget_and_provider_prefetch(self):
        from adapters import palimpsest_mcp as mcp
        from tests.test_hermes_provider_isolation import load_provider
        PalimpsestProvider = load_provider().PalimpsestProvider
        with patch.object(mcp, '_service', self.service):
            row = mcp.memory_remember('Orion timeout is 30 seconds', 'user')
            repair_verified(self.service, row, None)
            mcp.memory_consolidate([row['id']])
            provider = PalimpsestProvider()
            provider._ready = True
            provider.config = {}
            with patch.object(provider, '_call', side_effect=lambda name, args, **kw: self.service.dispatch(name.removeprefix('memory_'), args)):
                self.assertIn('Orion', provider.prefetch('Orion timeout'))
                first = mcp.memory_forget(row['id'], request_id='mcp-forget')
                self.assertEqual(mcp.memory_forget(row['id'], request_id='mcp-forget'), first)
                self.assertEqual(provider.prefetch('Orion timeout'), '')


    def test_cache_and_inflight_rerank_cannot_recall_after_direct_forget(self):
        row = self.remember()
        research = self.service.research
        class Provider:
            model_id = 'test-model'
            def embed(inner, texts):
                return SimpleNamespace(vectors=[[1, 0] for _ in texts], model_id='test-model', dimension=2)
        research.vector_provider = Provider()
        research.embed_current_memories()  # Repair history requires explicit materialization.
        self.assertTrue(self.service.dispatch('search_hybrid', {'query': 'Orion timeout'})['results'])
        self.assertTrue(research._query_embedding_cache)
        self.store.forget(row['id'])
        self.assertEqual(self.service.dispatch('search_hybrid', {'query': 'Orion timeout'})['results'], [])
        self.assertEqual(research._embedding_cache, {})
        self.assertEqual(research._query_embedding_cache, {})
        fresh = self.remember('Orion timeout is 60 seconds')
        research.embed_current_memories()
        def forget_during_embedding(texts):
            self.store.forget(fresh['id'])
            return SimpleNamespace(vectors=[[1, 0] for _ in texts], model_id='test-model', dimension=2)
        research._query_embedding_cache.clear()
        with patch.object(research.vector_provider, 'embed', side_effect=forget_during_embedding):
            self.assertEqual(self.service.dispatch('search_hybrid', {'query': 'Orion timeout'})['results'], [])
        self.assertEqual(research._embedding_cache, {})

    def test_gist_revision_closure_and_cross_scope_edges(self):
        old, leaf, gist, second = self.chain()
        gist_leaf = self.service.dispatch('correct', {'id': gist['id'], 'content': 'Orion timeout summary corrected', 'source': 'user'})
        foreign = Store(self.path, namespace='foreign', workspace='w').remember('Other scope remains', 'user')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO gist_sources VALUES(?,?)', (foreign['id'], old['id']))
        result = self.store.forget(leaf['id'])
        self.assertEqual(set(result['affected_ids']), {r['id'] for r in (old, leaf, gist, second, gist_leaf)})
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT status FROM memories WHERE id=?', (foreign['id'],)).fetchone()[0], 'active')
            self.assertEqual(db.execute('SELECT count(*) FROM gists').fetchone()[0], 0)

    def test_cleanup_unavailable_repeated_delete_and_invalid_limits(self):
        row = self.remember()
        self.track()
        self.store.forget(row['id'])
        self.service.research.vector_store = None
        pending = self.service.dispatch('forget_cleanup_process', {})
        self.assertEqual((pending['attempted'], pending['pending'], pending['reason_code']), (0, 1, 'vector_store_unavailable'))
        for limit in (0, -1, True, 1001, '1'):
            with self.assertRaises(ValueError):
                self.service.dispatch('forget_cleanup_process', {'limit': limit})
        self.service.research.vector_store = self.vectors
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {})['completed'], 1)
        self.store.forget(row['id'])
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {})['attempted'], 0)

    def test_linked_context_questions_cannot_be_reopened_after_forget(self):
        row = self.remember(visibility='private')
        question = self.service.dispatch('enqueue_clarification', {'question': 'Is Orion timeout 30 seconds?', 'fact_ids': [row['id']]}, principal=self.owner)
        self.assertEqual(self.service.dispatch('clarifications', {}, principal=self.other)['results'], [])
        self.store.forget(row['id'], principal=self.owner)
        self.assertEqual(self.service.dispatch('inspect_context', {'query': 'Orion timeout'}, principal=self.owner)['clarifications'], [])
        with self.assertRaises(ValueError):
            self.service.dispatch('clarification_reopen', {'id': question['id']}, principal=self.owner)

    def test_late_embedding_batch_cannot_recreate_cleaned_vector(self):
        row = self.remember()
        def forget_during_embedding(texts):
            self.store.forget(row['id'])
            self.service.dispatch('forget_cleanup_process', {})
            return SimpleNamespace(vectors=[[1, 0] for _ in texts], model_id='test-model', dimension=2, normalized=True)
        self.service.research.vector_provider = SimpleNamespace(model_id='test-model', embed=forget_during_embedding)
        result = self.service.dispatch('embed_current_memories', {'limit': 10})
        self.assertEqual(result['embedded'], 0)
        self.assertIsNone(self.vectors.get(row['id']))

    def test_concurrent_replay_and_audit_failure_roll_back_as_one_unit(self):
        row = self.remember()
        with self.store._connection() as db:
            prior_jobs = [tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')]
        args = {'id': row['id'], 'request_id': 'concurrent-forget'}
        with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                self.service.dispatch('forget', args, principal=self.owner)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')], prior_jobs)
        self.assertTrue(self.store.search('Orion timeout'))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.service.dispatch('forget', args, principal=self.owner), range(4)))
        self.assertTrue(all(r == results[0] for r in results))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='forget' AND outcome='ok'").fetchone()[0], 1)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch('forget', args, principal=self.other)

    def test_replay_write_failure_rolls_back_tombstones_and_local_indexes(self):
        row = self.remember()
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER reject_forget_request BEFORE INSERT ON requests BEGIN SELECT RAISE(ABORT,'replay unavailable'); END")
        with self.assertRaisesRegex(Exception, 'replay unavailable'):
            self.service.dispatch('forget', {'id': row['id'], 'request_id': 'rejected'}, principal=self.owner)
        self.assertTrue(self.store.search('Orion timeout'))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)

    def test_http_public_chain_replay_conflict_and_scope_spoofing(self):
        from adapters.global_http import serve
        with patch.dict(os.environ, {'PALIMPSEST_NAMESPACE': 'forget-test'}):
            server = serve(self.path, '127.0.0.1', 0, 'fixture-token', agent='owner', deployment='deploy', workspace='w')
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        from tests.test_vector_provenance import StubProvider
        http_service = server.RequestHandlerClass.service
        self.service.research.vector_provider = StubProvider()
        def call(op, args):
            request = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch',
                              data=json.dumps({'operation': op, 'args': args}).encode(),
                              headers={'Authorization': 'Bearer fixture-token', 'Content-Type': 'application/json'})
            with urlopen(request, timeout=5) as response:
                return json.load(response)['result']
        row = call('remember', {'content': 'Orion timeout is 30 seconds', 'source': 'user', 'visibility': 'private'})
        # Bind only this new disposable target; real repair invalidates its
        # bootstrap write and the cleanup worker acknowledges that destination.
        repair_verified(self.service, row, self.owner, backend=self.vectors)
        gist = call('consolidate', {'fact_ids': [row['id']]})['gist']
        repair_verified(self.service, gist, self.owner, backend=self.vectors)
        leaf = call('correct', {'id': row['id'], 'content': 'Orion timeout is 45 seconds', 'source': 'user'})
        self.assertGreater(self.service.dispatch('embed_current_memories', {'limit': 10}, principal=self.owner)['embedded'], 0)
        self.assertIsNotNone(self.vectors.get(leaf['id']))
        self.assertTrue(call('search_hybrid', {'query': 'Orion timeout', 'prefetch': True})['results'])
        # Exercise retry_pending with a genuine tracked vector, not an unknown
        # historical target that repair is deliberately forbidden to adopt.
        http_service.research.vector_store = None
        args = {'id': leaf['id'], 'request_id': 'http-forget'}
        result = call('forget', args)
        self.assertEqual(call('forget', args), result)
        self.assertEqual(call('search_hybrid', {'query': 'Orion timeout', 'prefetch': True})['results'], [])
        self.assertEqual(call('context_packet', {'query': 'Orion timeout'})['items'], [])
        self.assertEqual(call('forget_cleanup_process', {})['status'], 'retry_pending')
        self.assertIsNotNone(self.vectors.get(leaf['id']))
        # SQLite connections stay on their owning thread. The authenticated
        # transport observes durable deletion after the local worker commits it.
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['pending'], 0)
        for item in (row, gist, leaf):
            self.assertIsNone(self.vectors.get(item['id']))
        self.assertEqual(call('search_hybrid', {'query': 'Orion timeout', 'prefetch': True})['results'], [])
        for bad, status in ((dict(args, id=row['id']), 409), (dict(args, workspace='spoof'), 403)):
            with self.assertRaises(HTTPError) as caught:
                call('forget', bad)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()

    def test_cli_forget_and_cleanup_use_the_same_store_replay(self):
        from palimpsest.cli import main
        row = self.remember()
        def call(*argv):
            output = io.StringIO()
            with patch.object(sys, 'argv', ['palimpsest', '--db', str(self.path), '--namespace', 'forget-test', '--workspace', 'w', *argv]), contextlib.redirect_stdout(output):
                main()
            return json.loads(output.getvalue())
        args = ('forget', row['id'], '--request-id', 'cli-forget')
        result = call(*args)
        self.assertEqual(call(*args), result)
        self.assertEqual(self.store.forget(row['id'], request_id='cli-forget'), result)
        self.assertEqual(call('search', 'Orion timeout')['results'], [])
        self.assertEqual(call('forget-cleanup-process')['pending'], 1)

    def test_roles_missing_identity_and_read_only_provider_reject_writes(self):
        from contracts.operations import ContractPermissionError, UnsupportedArgument
        from palimpsest.security import Principal, RoleError
        from tests.test_hermes_provider_isolation import load_provider
        row = self.remember()
        remote = Service(self.store, require_principal=True)
        for op, args in (('forget', {'id': row['id']}), ('forget_cleanup_process', {})):
            with self.assertRaises(ContractPermissionError):
                remote.dispatch(op, args)
            reader = Principal('reader', 'owner', 'deploy', 'w', 'agent', 'credential')
            with self.assertRaises(RoleError):
                remote.dispatch(op, args, principal=reader)
            for key in ('namespace', 'workspace', 'principal', 'actor'):
                with self.assertRaises(UnsupportedArgument):
                    remote.dispatch(op, dict(args, **{key: 'spoof'}), principal=self.owner)
        provider = load_provider().PalimpsestProvider()
        provider.read_only = True
        for name in ('memory_forget', 'memory_forget_cleanup_process'):
            self.assertEqual(json.loads(provider.handle_tool_call(name, {'id': row['id']}))['error'], 'evaluation provider is read-only')

    def test_delete_success_with_lost_completion_record_is_safe_to_retry(self):
        row = self.remember()
        self.track()
        self.store.forget(row['id'])
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER lost_completion BEFORE UPDATE ON forget_cleanup_jobs WHEN NEW.status='complete' BEGIN SELECT RAISE(ABORT,'lost completion'); END")
        result = self.service.dispatch('forget_cleanup_process', {})
        self.assertEqual((result['failed'], result['pending']), (1, 1))
        self.assertIsNone(self.vectors.get(row['id']))
        with self.store._connection(write=True) as db:
            db.execute('DROP TRIGGER lost_completion')
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {})['completed'], 1)
        self.assert_no_recall()

    def test_hidden_dependents_do_not_leak_and_local_material_is_removed(self):
        row = self.remember()
        hidden = self.store.remember('Orion timeout private derived detail', 'user', category='gist', visibility='private', owner_agent='other', owner_deployment='deploy')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO gist_sources VALUES(?,?)', (hidden['id'], row['id']))
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', (row['id'], '[1,0]', 'test'))
            db.execute('INSERT INTO uncertainty VALUES(?,?,?,?,?)', (row['id'], .5, 'unknown', 'Orion timeout', self.store._now(db)))
            db.execute('INSERT INTO code_memory_links(namespace,workspace,memory_id,repository_id,file_id,path,line,revision,content_hash,agent,deployment) VALUES(?,?,?,?,?,?,?,?,?,?,?)', (self.store.namespace, 'w', row['id'], 1, 1, 'fixture.py', 1, 'rev', 'hash', 'owner', 'deploy'))
        result = self.service.dispatch('forget', {'id': row['id']}, principal=self.owner)
        self.assertNotIn(hidden['id'], result['affected_ids'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT status FROM memories WHERE id=?', (hidden['id'],)).fetchone()[0], 'deleted')
            self.assertEqual(db.execute('SELECT count(*) FROM embeddings').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM uncertainty').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT status,invalidation_reason FROM code_memory_links').fetchone()[:], ('invalidated', 'forgotten'))

    def test_linked_learning_evidence_is_retained_but_not_supplied_as_context(self):
        row = self.remember(visibility='private')
        attribution = self.service.dispatch('retrieval_attribution', {'query': 'Orion timeout'}, principal=self.owner)['attributions'][0]['attribution']['id']
        self.service.dispatch('usefulness_feedback', {'attribution_id': attribution, 'note': 'Orion timeout private report', 'usefulness': .2}, principal=self.owner)
        self.assertNotIn('Orion timeout private report', json.dumps(self.service.dispatch('inspect_context', {'query': 'Orion'}, principal=self.other)))
        self.store.forget(row['id'], principal=self.owner)
        self.assertNotIn('Orion timeout private report', json.dumps(self.service.dispatch('inspect_context', {'query': 'Orion'}, principal=self.owner)))
        self.assertIn('Orion timeout private report', json.dumps(self.service.dispatch('learning_summary', {}, principal=self.owner)))
        self.assertNotIn('Orion timeout private report', json.dumps(self.service.dispatch('learning_summary', {}, principal=self.other)))

    def test_link_and_uncertainty_writes_cannot_reactivate_forgotten_material(self):
        row = self.remember()
        self.store.forget(row['id'])
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.service.dispatch('set_uncertainty', {'fact_id': row['id'], 'confidence': .5, 'reason': 'Orion timeout'})
        with patch.object(self.service.code_index, '_indexed_repo', return_value={'id': 1, 'path': self.tmp.name}):
            with self.assertRaisesRegex(ValueError, 'memory not available'):
                self.service.dispatch('code_link_memory', {'memory_id': row['id'], 'repository': self.tmp.name, 'path': 'fixture.py', 'line': 1, 'revision': 'rev'}, principal=self.owner)

    def test_global_forget_invalidates_workspace_rerank_cache(self):
        global_store = Store(self.path, namespace=self.store.namespace, workspace='global')
        provider = SimpleNamespace(model_id='test-model', embed=lambda texts: SimpleNamespace(vectors=[[1, 0] for _ in texts], model_id='test-model', dimension=2))
        research = self.service.research
        research.vector_provider = provider
        # Bind the global fixture's actual new target before repair; no unknown
        # historical destination is adopted by a workspace-scoped reader.
        from tests.retention_fixtures import remember_verified
        row = remember_verified(global_store, 'Orion timeout global fact', 'user', backend=self.vectors)
        global_layer = Service(global_store).research
        global_layer.vector_store = self.vectors
        global_layer.vector_provider = provider
        global_layer.embed_current_memories()
        self.assertTrue(self.service.dispatch('search_hybrid', {'query': 'Orion timeout'})['results'])
        self.assertTrue(research._query_embedding_cache)
        global_store.forget(row['id'])
        self.assertEqual(self.service.dispatch('search_hybrid', {'query': 'Orion timeout'})['results'], [])
        self.assertEqual(research._embedding_cache, {})
        self.assertEqual(research._query_embedding_cache, {})


if __name__ == '__main__':
    unittest.main()
