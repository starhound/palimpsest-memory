"""Issue 10: disposable data only; retention is not cascade-forget erasure."""
import json
import os
import contextlib
import io
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.merge import export_facts
from palimpsest.vector_store import SQLiteVectorStore
from tests.retention_fixtures import repair_verified


class RetentionReceiptTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0', 'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'memory.db'
        self.store = Store(self.path, namespace='retention-test', workspace='w')
        self.service = Service(self.store)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.now = '2026-01-01T00:00:00Z'

    def fact(self, content='Zorblax unique payload', **kw):
        row = self.service.dispatch('remember', dict(content=content, source='user', visibility='private', **kw), principal=self.owner)
        self.service.dispatch('set_retention', dict(fact_id=row['id'], expires_at='2000-01-01T00:00:00Z'), principal=self.owner)
        return row

    def preview(self, **kw):
        return self.service.dispatch('retention_preview', dict(now=self.now, **kw), principal=self.owner)

    def tracked_fact(self, vectors, content='Zorblax unique payload'):
        """NEW materialization before expiry, never adoption of a legacy row."""
        from tests.test_vector_provenance import StubProvider
        row = self.service.dispatch('remember', dict(content=content, source='user', visibility='private'), principal=self.owner)
        row = repair_verified(self.service, row, self.owner, backend=vectors)
        self.service.research.vector_store = vectors
        self.service.research.vector_provider = StubProvider()
        result = self.service.dispatch('embed_current_memories', {'limit': 10}, principal=self.owner)
        self.assertEqual(result['embedded'], 1)
        self.service.research.vector_provider = None
        self.service.dispatch('set_retention', dict(fact_id=row['id'], expires_at='2000-01-01T00:00:00Z'), principal=self.owner)
        return row

    def execute(self, preview, **kw):
        args = dict(now=self.now, policy_version='retention-purge-v1', preview_hash=preview['preview_hash'], confirmed=True, request_id='purge')
        args.update(kw)
        return self.service.dispatch('retention_execute', args, principal=self.owner)

    def test_preview_counts_reasons_scope_and_no_mutation(self):
        self.fact()
        hidden = self.service.dispatch('remember', dict(content='Hidden private payload', source='user', visibility='private'), principal=self.other)
        self.service.dispatch('set_retention', dict(fact_id=hidden['id'], expires_at='2000-01-01'), principal=self.other)
        with self.store._connection() as db:
            before = '\n'.join(db.iterdump())
        result = self.preview()
        with self.store._connection() as db:
            self.assertEqual(before, '\n'.join(db.iterdump()))
        self.assertEqual(result['counts']['eligible'], 1)
        self.assertEqual(result['counts']['scoped'], 1)
        self.assertEqual(result['reasons']['expired_delete'], 1)
        self.assertNotIn('payload', json.dumps(result))
        self.assertNotIn(hidden['id'], json.dumps(result))

    def test_execute_scrubs_payload_search_export_inspection_and_receipt(self):
        row = self.fact()
        preview = self.preview()
        receipt = self.execute(preview)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(self.execute(preview), receipt)
        self.assertEqual(self.store.search('Zorblax'), [])
        self.assertEqual(export_facts(self.store), [])
        self.assertNotIn('Zorblax', json.dumps(self.store.inspect(row['id'], principal=self.owner)))
        self.assertNotIn('Zorblax', json.dumps(self.store.audit_list()))
        self.assertTrue(self.store.audit_verify()['valid'])
        verified = self.service.dispatch('retention_receipt', {'request_id': 'purge'}, principal=self.owner)
        self.assertTrue(verified['valid'])
        self.assertEqual(verified['receipt'], receipt)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memory_fts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM memory_entities').fetchone()[0], 0)
            self.assertNotIn('Zorblax', '\n'.join(db.iterdump()))
        with self.store._connection(write=True) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('DELETE FROM retention_receipts')

    def test_receipt_verification_uses_a_read_snapshot_without_writer_admission(self):
        self.fact()
        preview = self.preview()
        original = self.execute(preview)
        reopened = Store(self.path, namespace=self.store.namespace, workspace=self.store.workspace, read_only=True)
        before = self.path.read_bytes()
        with patch('palimpsest.operator_mode.writer_lease', side_effect=AssertionError('receipt must not acquire a writer lease')):
            for store in (reopened, self.store):
                with patch.object(store, '_open_connection', wraps=store._open_connection) as connect:
                    verified = store.retention_receipt('purge', principal=self.owner)
                connect.assert_called_once_with()
                self.assertEqual(verified, {
                    'receipt': original, 'valid': True, 'anchored': False,
                    'verification_scope': 'local_audit_chain; retain signed audit checkpoint externally for adversarial rewrite detection',
                })
                with self.assertRaisesRegex(ValueError, 'retention receipt not available'):
                    store.retention_receipt('purge', principal=self.other)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.execute(preview), original)

    def test_receipt_and_replay_require_matching_successful_audit_outcome(self):
        append = self.store.audit_event
        for field in ('outcome', 'resource', 'principal', 'counts', 'policy_version'):
            with self.subTest(field=field):
                request_id = 'audit-outcome-' + field
                self.fact('Synthetic outcome payload ' + field)
                preview = self.preview()

                def append_inconsistent(request_id, principal, operation, resource, outcome, details, *, field=field):
                    if operation != 'retention_execute':
                        return append(request_id, principal, operation, resource, outcome, details)
                    if field == 'outcome':
                        outcome = 'error'
                    elif field == 'resource':
                        resource = 'unrelated'
                    elif field == 'principal':
                        principal = 'other:deploy'
                    elif field == 'counts':
                        details = dict(details, counts=dict(details['counts'], local_payloads_purged=True))
                    elif field == 'policy_version':
                        details = dict(details, policy_version='unrelated')
                    return append(request_id, principal, operation, resource, outcome, details)

                with patch.object(self.store, 'audit_event', side_effect=append_inconsistent):
                    original = self.store.retention_execute(self.now, preview['policy_version'], preview['preview_hash'],
                                                            True, request_id, principal=self.owner)
                counts = original['counts']
                assert isinstance(counts, dict)
                self.assertEqual(counts['local_payloads_purged'], 1)
                # The synthetic event's chain is intact; it does not attest this outcome.
                self.assertTrue(self.store.audit_verify()['valid'])
                before = self.path.read_bytes()
                verified = self.store.retention_receipt(request_id, principal=self.owner)
                self.assertFalse(verified['valid'])
                self.assertFalse(verified['anchored'])
                with self.assertRaisesRegex(ValueError, 'retention receipt integrity failure'):
                    self.store.retention_execute(self.now, preview['policy_version'], preview['preview_hash'],
                                                 True, request_id, principal=self.owner)
                self.assertEqual(self.path.read_bytes(), before)

    def test_malformed_receipt_and_type_changed_cache_fail_closed(self):
        self.fact()
        preview = self.preview()
        original = self.execute(preview)
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='retention_receipts_no_update'").fetchone()[0]
        for stored in ('{', '[]', json.dumps({k: v for k, v in original.items() if k != 'receipt_hash'})):
            with self.subTest(stored=stored[:2]):
                with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute('DROP TRIGGER retention_receipts_no_update')
                    db.execute('UPDATE retention_receipts SET receipt_json=?', (stored,))
                    db.execute(trigger)
                with self.assertRaisesRegex(ValueError, '^retention receipt integrity failure$'):
                    self.store.retention_receipt('purge', principal=self.owner)
                with self.assertRaisesRegex(ValueError, '^retention receipt integrity failure$'):
                    self.execute(preview)
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP TRIGGER retention_receipts_no_update')
            db.execute('UPDATE retention_receipts SET receipt_json=?', (json.dumps(original),))
            db.execute(trigger)
            counts = original['counts']
            assert isinstance(counts, dict)
            altered = dict(original, counts=dict(counts, local_payloads_purged=True))
            self.assertEqual(altered, original)  # Python equality does not distinguish 1 from True.
            db.execute("UPDATE requests SET result_json=? WHERE request_id='purge'", (json.dumps(altered),))
        self.assertTrue(self.store.retention_receipt('purge', principal=self.owner)['valid'])
        with self.assertRaisesRegex(ValueError, '^retention receipt integrity failure$'):
            self.execute(preview)

    def test_malformed_cached_results_refuse_direct_replay_without_writes(self):
        self.fact()
        preview = self.preview()

        def execute(now=self.now):
            return self.store.retention_execute(now, preview['policy_version'], preview['preview_hash'],
                                                True, 'purge', principal=self.owner)

        original = execute()
        counts = original['counts']
        assert isinstance(counts, dict)
        self.assertEqual(counts['local_payloads_purged'], 1)
        before = self.path.read_bytes()
        with patch('palimpsest.retention.plan', side_effect=AssertionError('replay must not replan')):
            with patch.object(self.store, '_open_connection', wraps=self.store._open_connection) as connect:
                self.assertEqual(execute(), original)
            connect.assert_called_once_with()
            self.assertEqual(self.path.read_bytes(), before)

            for label, stored in (
                ('invalid JSON', '{'),
                ('invalid text encoding', b'{"extra":"\xff"}'),
                ('null', 'null'),
                ('array', '[]'),
                ('string', json.dumps('0' * 64)),
                ('nonfinite number', json.dumps(dict(original, extra=float('nan')))),
                ('lone surrogate', json.dumps(dict(original, extra='\ud800'))),
                ('duplicate key', '{"status":null,' + json.dumps(original)[1:]),
            ):
                with self.subTest(cache=label):
                    with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                        db.execute('UPDATE requests SET result_json=CAST(? AS TEXT) WHERE request_id=?', (stored, 'purge'))
                    before = self.path.read_bytes()
                    with self.assertRaisesRegex(ValueError, '^retention receipt integrity failure$') as caught:
                        execute()
                    self.assertIs(type(caught.exception), ValueError)
                    self.assertEqual(self.path.read_bytes(), before)

            malformed = b'{"extra":"\xff"}'
            with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE requests SET result_json=CAST(? AS TEXT) WHERE request_id=?', (malformed, 'purge'))
            before = self.path.read_bytes()
            with self.assertRaises(IdempotencyConflict):
                execute(now='2027-01-01T00:00:00Z')
            self.assertEqual(self.path.read_bytes(), before)

            with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE requests SET operation=? WHERE request_id=?', ('remember', 'purge'))
            before = self.path.read_bytes()
            with self.assertRaises(IdempotencyConflict):
                execute()
            self.assertEqual(self.path.read_bytes(), before)

        verified = self.store.retention_receipt('purge', principal=self.owner)
        self.assertEqual(verified['receipt'], original)
        self.assertTrue(verified['valid'])

    def test_immutable_evidence_blocks_not_tombstone_erasure(self):
        row = self.fact()
        self.service.dispatch('evidence_append', dict(content=row['content'], source='user', memory_ids=[row['id']]))
        preview = self.preview()
        self.assertEqual(preview['counts']['eligible'], 0)
        self.assertEqual(preview['reasons']['retained_material'], 1)
        receipt = self.execute(preview)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 0)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        self.assertTrue(self.service.dispatch('evidence_verify', {})['valid'])

    def test_keyed_write_and_correction_source_material_block_purge(self):
        self.fact(request_id='write-with-retained-result')
        row = self.fact('Other retained correction payload')
        repair_verified(self.service, row, self.owner)
        self.service.dispatch('correct', dict(id=row['id'], content='New correction payload', source='user'), principal=self.owner)
        result = self.preview()
        self.assertEqual(result['counts']['eligible'], 0)
        self.assertGreaterEqual(result['reasons']['retained_material'], 2)

    def test_stale_preview_confirmation_replay_and_principal_binding(self):
        self.fact()
        preview = self.preview()
        with self.assertRaises(ValueError):
            self.execute(preview, confirmed=False)
        self.fact('Second unique payload')
        with self.assertRaises(ValueError):
            self.execute(preview)
        preview = self.preview()
        self.execute(preview)
        with self.assertRaises(IdempotencyConflict):
            self.execute(preview, now='2027-01-01T00:00:00Z')
        with self.assertRaises((ValueError, PermissionError, IdempotencyConflict)):
            self.service.dispatch('retention_receipt', {'request_id': 'purge'}, principal=self.other)

    def test_evidence_added_after_preview_prevents_execution(self):
        row = self.fact()
        preview = self.preview()
        self.service.dispatch('evidence_append', dict(content='Retained supporting fragment', source='user', memory_ids=[row['id']]))
        with self.assertRaisesRegex(ValueError, 'preview changed'):
            self.execute(preview)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        self.assertEqual(self.preview()['counts']['eligible'], 0)

    def test_audit_or_replay_write_failure_rolls_back_payload_and_outbox(self):
        row = self.fact()
        preview = self.preview()
        with self.store._connection() as db:
            prior_jobs = [tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')]
        with patch.object(self.store, 'audit_event', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                self.execute(preview)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER reject_retention_request BEFORE INSERT ON requests BEGIN SELECT RAISE(ABORT,'replay unavailable'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'replay unavailable'):
            self.execute(preview)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM forget_cleanup_jobs ORDER BY job_id')], prior_jobs)
            self.assertEqual(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 0)

    def test_legacy_purge_requires_explicit_execution_and_scope_authorization(self):
        row = self.fact()
        with self.assertRaises(ValueError):
            self.service.dispatch('purge_expired', {}, principal=self.owner)
        with self.assertRaises(ValueError):
            self.service.dispatch('set_retention', dict(fact_id=row['id'], expires_at='2000-01-01'), principal=self.other)
        with self.assertRaises(ValueError):
            self.service.dispatch('set_retention', dict(fact_id=row['id'], expires_at='not-a-date'), principal=self.owner)

    def test_local_failure_rolls_back_receipt_audit_and_payload(self):
        row = self.fact()
        preview = self.preview()
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER fail_purge BEFORE UPDATE OF content ON memories BEGIN SELECT RAISE(ABORT,'purge failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.execute(preview)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 0)
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE request_id='purge'").fetchone())

    def test_vector_failure_pending_receipt_restart_cleanup_and_no_recall(self):
        vectors = SQLiteVectorStore(str(Path(self.tmp.name) / 'vectors.db'))
        self.addCleanup(vectors.close)
        row = self.tracked_fact(vectors)
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', (row['id'], '[1,0]', 'synthetic'))
        preview = self.preview()
        receipt = self.execute(preview)
        self.assertEqual(receipt['external_vectors'], 'queued_not_certified')
        with patch.object(vectors, 'delete', side_effect=RuntimeError('Zorblax private backend error')):
            result = self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        self.assertEqual(result['failed'], 1)
        self.assertIsNotNone(vectors.get(row['id']))
        for op in ('search', 'search_hybrid', 'embedding_search'):
            self.assertEqual(self.service.dispatch(op, {'query': 'Zorblax', 'as_of': '1999-01-01'}, principal=self.owner)['results'], [])
        restarted = Service(Store(self.path, namespace='retention-test', workspace='w'))
        restarted.research.vector_store = vectors
        self.assertEqual(restarted.dispatch('forget_cleanup_process', {}, principal=self.owner)['completed'], 1)
        self.assertIsNone(vectors.get(row['id']))
        self.assertEqual(self.execute(preview), receipt)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM embeddings').fetchone()[0], 0)
            self.assertNotIn('Zorblax', '\n'.join(db.iterdump()))

    def test_fresh_execution_cannot_certify_no_work_for_prior_pending_purge(self):
        vectors = SQLiteVectorStore(str(self.path) + '.vectors.sqlite3')
        self.addCleanup(vectors.close)
        row = self.tracked_fact(vectors)
        original_preview = self.preview()
        original = self.execute(original_preview)
        self.assertEqual(original['status'], 'partial_vector_cleanup_pending')
        with patch.object(vectors, 'delete', side_effect=RuntimeError('Zorblax backend secret')):
            self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['failed'], 1)
        preview = self.preview()
        self.assertEqual(preview['reasons']['already_purged'], 1)
        self.assertEqual(preview['cleanup']['pending_vector_jobs'], 1)
        pending = self.execute(preview, request_id='pending-again')
        self.assertEqual(pending['status'], 'partial_vector_cleanup_pending')
        self.assertEqual(pending['external_vectors'], 'queued_not_certified')
        self.assertEqual(pending['counts']['local_payloads_purged'], 0)
        self.assertEqual(pending['counts']['external_vector_jobs_queued'], 0)
        self.assertEqual(pending['counts']['external_vector_jobs_pending'], 1)
        self.assertIsNotNone(vectors.get(row['id']))
        self.assertEqual(export_facts(self.store), [])
        for operation in ('search', 'search_hybrid', 'embedding_search'):
            for historical in ({}, {'as_of': '1999-01-01'}):
                self.assertEqual(self.service.dispatch(operation, dict(query='Zorblax', **historical), principal=self.owner)['results'], [])
        for result in (preview, pending, self.store.audit_list(), self.store.inspect(row['id'], principal=self.owner)):
            self.assertNotIn('Zorblax', json.dumps(result))
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['completed'], 1)
        self.assertIsNone(vectors.get(row['id']))
        # Immutable receipts describe their execution snapshot, never a live inventory.
        self.assertEqual(self.execute(original_preview), original)
        self.assertEqual(self.execute(preview, request_id='pending-again'), pending)
        with self.assertRaisesRegex(ValueError, 'preview changed'):
            self.execute(preview, request_id='stale-after-cleanup')
        complete_preview = self.preview()
        self.assertEqual(complete_preview['cleanup']['pending_vector_jobs'], 0)
        complete = self.execute(complete_preview, request_id='after-cleanup')
        self.assertEqual(complete['status'], 'local_payload_purge_complete')
        self.assertEqual(complete['external_vectors'], 'no_work')
        self.assertEqual(complete['counts']['external_vector_jobs_pending'], 0)
        self.assertTrue(self.store.retention_receipt('after-cleanup', principal=self.owner)['valid'])
        self.assertTrue(self.store.audit_verify()['valid'])

    def test_pending_cleanup_aggregate_is_owner_namespace_workspace_scoped(self):
        row = self.fact()
        self.execute(self.preview())
        for ns, ws, owner in (('foreign', 'w', self.owner), ('retention-test', 'elsewhere', Identity('owner', 'deploy', 'elsewhere')), ('retention-test', 'w', self.other)):
            foreign = Service(Store(self.path, namespace=ns, workspace=ws))
            hidden = foreign.dispatch('remember', dict(content='Foreign cleanup secret', source='user'), principal=owner)
            foreign.dispatch('set_retention', dict(fact_id=hidden['id'], expires_at='2000-01-01'), principal=owner)
            foreign.dispatch('forget', {'id': hidden['id']}, principal=owner)
        result = self.preview()
        self.assertEqual(result['cleanup']['pending_vector_jobs'], 1)
        self.assertEqual(result['counts']['scoped'], 1)
        receipt = self.execute(result, request_id='scoped-pending')
        self.assertEqual(receipt['counts']['external_vector_jobs_pending'], 1)
        self.assertNotIn(row['id'], json.dumps(receipt))
        self.assertNotIn('Foreign', json.dumps(receipt))
        # Another owner can observe only their own pending obligation.
        other = self.service.dispatch('retention_preview', {'now': self.now}, principal=self.other)
        self.assertEqual(other['cleanup']['pending_vector_jobs'], 1)

    def test_prior_purge_with_new_retained_history_is_explicit_hold_not_complete(self):
        row = self.fact()
        self.execute(self.preview())
        vectors = self._history_database()
        vectors.db.execute('INSERT INTO palimpsest_vector_migrations VALUES(?)', (json.dumps({row['id']: ['legacy', 'Zorblax retained copy']}),))
        vectors.db.commit()
        preview = self.preview()
        self.assertEqual(preview['reasons']['already_purged'], 1)
        self.assertEqual(preview['counts']['blocked'], 0)
        result = self.execute(preview, request_id='history-after-purge')
        self.assertEqual(result['status'], 'partial_policy_hold')
        self.assertEqual(result['retained_evidence']['vector_migration_snapshots'], 1)
        self.assertEqual(result['counts']['local_payloads_purged'], 0)
        self.assertNotIn('Zorblax', json.dumps(result))
        self.assertIn('Zorblax', json.dumps(self._migration_previous(vectors)))
        self.assertTrue(self.store.retention_receipt('history-after-purge', principal=self.owner)['valid'])

    def test_unknown_cleanup_status_fails_closed_without_mutation_or_details(self):
        row = self.fact()
        preview = self.preview()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE forget_cleanup_jobs SET status='Zorblax unknown backend state' WHERE fact_id=?", (row['id'],))
        for call in (self.preview, lambda: self.execute(preview)):
            with self.assertRaisesRegex(ValueError, 'vector cleanup state is unknown') as caught:
                call()
            self.assertNotIn('Zorblax', str(caught.exception))
        self.assertEqual(self.store.inspect(row['id'], principal=self.owner)['content'], row['content'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 0)

    def test_delayed_cleanup_is_still_pending_and_preview_is_read_only(self):
        row = self.fact()
        self.execute(self.preview())
        with self.store._connection(write=True) as db:
            db.execute("UPDATE forget_cleanup_jobs SET not_before='2999-01-01T00:00:00Z',last_error='Zorblax backend secret' WHERE fact_id=?", (row['id'],))
        self.assertEqual(self.store.forget_cleanup_jobs(principal=self.owner), [])
        with self.store._connection() as db:
            before = '\n'.join(db.iterdump())
        preview = self.preview()
        self.assertEqual(preview['cleanup']['pending_vector_jobs'], 1)
        with self.store._connection() as db:
            self.assertEqual('\n'.join(db.iterdump()), before)
        result = self.execute(preview, request_id='delayed-cleanup')
        self.assertEqual(result['status'], 'partial_vector_cleanup_pending')
        self.assertNotIn('Zorblax', json.dumps(result))
        self.assertNotIn('2999-01-01T00:00:00Z', json.dumps(result))
        self.assertNotIn('not_before', json.dumps(result))
        self.assertNotIn('last_error', json.dumps(result))

    def test_unknown_foreign_cleanup_state_does_not_leak_or_block_owner(self):
        self.fact()
        hidden = self.service.dispatch('remember', dict(content='Foreign cleanup secret', source='user'), principal=self.other)
        self.service.dispatch('set_retention', dict(fact_id=hidden['id'], expires_at='2000-01-01'), principal=self.other)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE forget_cleanup_jobs SET status='Foreign unknown state' WHERE fact_id=?", (hidden['id'],))
        result = self.execute(self.preview())
        self.assertEqual(result['counts']['local_payloads_purged'], 1)
        self.assertEqual(result['counts']['external_vector_jobs_pending'], 1)
        self.assertNotIn('Foreign', json.dumps(result))
        with self.assertRaisesRegex(ValueError, 'vector cleanup state is unknown'):
            self.service.dispatch('retention_preview', {'now': self.now}, principal=self.other)

    def test_mixed_terminal_hold_preserves_immutable_replay_and_shared_capture_key(self):
        disposable = self.fact('Qwernox disposable payload')
        args = dict(conversation_id='retention-c', session_id='s', turn_id='durable', content='remember that Heldforth prefers tea')
        source = self.service.dispatch('ingest_turn', args, principal=self.owner)
        approved = self.service.dispatch('candidate_approve', {'id': source['candidate_id']}, principal=self.owner)
        self.service.dispatch('set_retention', dict(fact_id=approved['memory_id'], expires_at='2000-01-01'), principal=self.owner)
        sensitive_args = dict(args, turn_id='sensitive', content='remember that password=synthetic-retention-secret')
        sensitive = self.service.dispatch('ingest_turn', sensitive_args, principal=self.owner)
        self.assertEqual(sensitive['status'], 'rejected_secret')
        key_path = Path(str(self.path) + '.capture-key')
        key_before = key_path.stat()
        with self.store._connection() as db:
            evidence_before = {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table)] for table in ('source_turns', 'source_turn_receipts')}
            triggers_before = [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")]
        preview = self.preview()
        self.assertEqual(preview['counts']['eligible'], 1)
        self.assertEqual(preview['reasons']['retained_material'], 1)
        receipt = self.execute(preview)
        self.assertEqual(receipt['status'], 'partial_policy_hold')
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertGreaterEqual(receipt['counts']['external_vector_jobs_pending'], 1)
        self.assertEqual(self.service.dispatch('ingest_turn', args, principal=self.owner), source)
        self.assertEqual(self.service.dispatch('ingest_turn', sensitive_args, principal=self.owner), sensitive)
        self.assertEqual((key_path.stat().st_ino, key_path.stat().st_mtime_ns), (key_before.st_ino, key_before.st_mtime_ns))
        # Held evidence is deliberately still readable: do not claim its erasure.
        self.assertIn('Heldforth', json.dumps(self.store.source_turn_inspect(source['source_turn_id'], principal=self.owner)))
        self.assertIn('Heldforth', json.dumps(export_facts(self.store)))
        for result in (receipt, export_facts(self.store), self.store.audit_list(), self.store.inspect(disposable['id'], principal=self.owner)):
            self.assertNotIn('Qwernox', json.dumps(result))
            self.assertNotIn('synthetic-retention-secret', json.dumps(result))
        self.assertNotIn('Heldforth', json.dumps(receipt))
        self.assertTrue(self.store.retention_receipt('purge', principal=self.owner)['valid'])
        with self.store._connection() as db:
            self.assertEqual({table: [tuple(r) for r in db.execute('SELECT * FROM ' + table)] for table in evidence_before}, evidence_before)
            self.assertEqual([tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")], triggers_before)

    def test_policy_deadline_reasons_and_namespace_workspace_ownership(self):
        due = self.fact()
        future = self.fact('Future payload')
        hold = self.fact('Held payload')
        invalid = self.fact('Legacy invalid deadline')
        self.service.dispatch('set_retention', dict(fact_id=future['id'], expires_at='2026-01-01T00:30:00-01:00'), principal=self.owner)
        self.service.dispatch('set_retention', dict(fact_id=hold['id'], expires_at='2000-01-01', policy='suppress'), principal=self.owner)
        with self.store._connection(write=True) as db:
            db.execute('UPDATE retention SET expires_at=? WHERE fact_id=?', ('invalid', invalid['id']))
        foreign_ids = []
        for ns, ws in (('foreign', 'w'), ('retention-test', 'other-workspace')):
            foreign = Service(Store(self.path, namespace=ns, workspace=ws))
            row = foreign.dispatch('remember', {'content': 'Outside scope', 'source': 'user'})
            foreign.dispatch('set_retention', dict(fact_id=row['id'], expires_at='2000-01-01'))
            foreign_ids.append(row['id'])
        shared = self.service.dispatch('remember', {'content': 'Other owner shared record', 'source': 'user'}, principal=self.other)
        self.service.dispatch('set_retention', dict(fact_id=shared['id'], expires_at='2000-01-01'), principal=self.other)
        result = self.preview()
        self.assertEqual(result['counts'], {'scoped': 4, 'eligible': 1, 'blocked': 2})
        self.assertEqual(result['reasons']['not_due'], 1)
        self.assertEqual(result['reasons']['invalid_deadline'], 1)
        self.assertEqual(result['reasons']['policy_hold'], 1)
        self.execute(result)
        with self.store._connection() as db:
            for ident in [*foreign_ids, shared['id']]:
                self.assertEqual(db.execute('SELECT status FROM memories WHERE id=?', (ident,)).fetchone()[0], 'active')
        with self.assertRaises(ValueError):
            self.service.dispatch('set_retention', dict(fact_id=shared['id'], expires_at='2000-01-01'), principal=self.owner)

    def test_receipt_tamper_detection_and_concurrent_idempotency(self):
        self.fact()
        preview = self.preview()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.execute(preview), range(3)))
        self.assertTrue(all(r == results[0] for r in results))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='retention_execute'").fetchone()[0], 1)
        # Simulated offline attacker bypasses the immutable trigger, but cannot
        # silently change the receipt while preserving its audit commitment.
        altered = dict(results[0], status='forged')
        import hashlib
        from palimpsest.audit import canonical
        altered['receipt_hash'] = hashlib.sha256(canonical({k: v for k, v in altered.items() if k != 'receipt_hash'})).hexdigest()
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            trigger_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='retention_receipts_no_update'").fetchone()[0]
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP TRIGGER retention_receipts_no_update')
            db.execute('UPDATE retention_receipts SET receipt_json=?', (json.dumps(altered),))
            db.execute(trigger_sql)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT sql FROM sqlite_master WHERE name='retention_receipts_no_update'").fetchone()[0], trigger_sql)
            before = '\n'.join(db.iterdump())
        source_before = self.path.read_bytes()
        verified = self.store.retention_receipt('purge', principal=self.owner)
        self.assertFalse(verified['valid'])
        self.assertEqual(verified['receipt'], altered)
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.store.retention_execute(self.now, 'retention-purge-v1', preview['preview_hash'],
                                         True, 'purge', principal=self.owner)
        with self.store._connection() as db:
            self.assertEqual('\n'.join(db.iterdump()), before)
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE retention_receipts SET receipt_json=?', ('{}',))
        self.assertEqual(self.path.read_bytes(), source_before)
        # Service records a failed-request audit, but must not mutate payloads,
        # receipts, cleanup obligations or the idempotency result on refusal.
        with self.assertRaisesRegex(ValueError, 'integrity'):
            self.execute(preview)
        with self.store._connection() as db:
            after = '\n'.join(db.iterdump())
            event = db.execute('SELECT operation,outcome FROM audit_events ORDER BY id DESC LIMIT 1').fetchone()
            self.assertEqual(tuple(event), ('retention_execute', 'error'))
        without_audits = lambda dump: [line for line in dump.splitlines()
                                      if not line.startswith(('INSERT INTO "audit_events"', 'INSERT INTO "audit_chain"',
                                                              'INSERT INTO "sqlite_sequence" VALUES(\'audit_events\','))]
        self.assertEqual(without_audits(after), without_audits(before))
        self.assertEqual(after.count('INSERT INTO "audit_events"'), before.count('INSERT INTO "audit_events"') + 1)
        self.assertTrue(self.store.audit_verify()['valid'])

    def test_source_document_gist_and_extension_reference_are_holds(self):
        source = self.fact('Retained source turn payload')
        self.store.ingest_turn('c', 's', 't', source['content'])
        root = self.fact('Summary source payload')
        repair_verified(self.service, root, self.owner)
        self.service.dispatch('consolidate', {'fact_ids': [root['id']]}, principal=self.owner)
        extension = self.fact('Extension reference payload')
        document = self.fact('Retained document payload')
        with self.store._connection(write=True) as db:
            db.execute('INSERT INTO documents(name,content,sha256) VALUES(?,?,?)', ('synthetic.md', document['content'], 'synthetic-hash'))
            db.execute('CREATE TABLE extension_evidence (memory_id TEXT, details TEXT)')
            db.execute('INSERT INTO extension_evidence VALUES(?,?)', (extension['id'], 'Retained fragment'))
        result = self.preview()
        self.assertEqual(result['counts']['eligible'], 0)
        self.assertEqual(result['reasons']['retained_material'], 4)
        self.assertEqual(self.execute(result)['status'], 'partial_policy_hold')

    def test_roles_scope_spoofing_and_literal_confirmation(self):
        from contracts.operations import ContractPermissionError, UnsupportedArgument
        from palimpsest.security import Principal, RoleError
        self.fact()
        preview = self.preview()
        remote = Service(self.store, require_principal=True)
        with self.assertRaises(ContractPermissionError):
            remote.dispatch('retention_preview', {})
        reader = Principal('reader', 'owner', 'deploy', 'w', 'agent', 'credential')
        args = dict(now=self.now, policy_version='retention-purge-v1', preview_hash=preview['preview_hash'], confirmed=True, request_id='purge')
        with self.assertRaises(RoleError):
            remote.dispatch('retention_execute', args, principal=reader)
        for key in ('namespace', 'workspace', 'actor', 'principal'):
            with self.assertRaises(UnsupportedArgument):
                remote.dispatch('retention_execute', dict(args, **{key: 'spoof'}), principal=self.owner)
        for confirmed in (1, 'true', None, False):
            with self.assertRaises(ValueError):
                self.execute(preview, confirmed=confirmed)
        with self.assertRaises(ValueError):
            self.preview(policy_version='unreviewed-v2')

    def test_payload_purge_requeues_cleanup_even_after_prior_forget_completed(self):
        vectors = SQLiteVectorStore(str(Path(self.tmp.name) / 'prior-vectors.db'))
        self.addCleanup(vectors.close)
        row = self.tracked_fact(vectors)
        self.store.forget(row['id'], principal=self.owner)
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['completed'], 1)
        result = self.execute(self.preview())
        self.assertEqual(result['counts']['local_payloads_purged'], 1)
        self.assertEqual(result['counts']['external_vector_jobs_queued'], 1)
        self.assertEqual(result['counts']['external_vector_jobs_pending'], 1)
        self.assertEqual(result['external_vectors'], 'queued_not_certified')
        self.assertEqual(result['status'], 'partial_vector_cleanup_pending')
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['completed'], 1)
        self.assertEqual(self.store.inspect(row['id'])['content'], '')

    def test_hermes_contract_and_read_only_mutation_denial(self):
        from tests.test_hermes_provider_isolation import load_provider
        from contracts.operations import REGISTRY
        provider = load_provider().PalimpsestProvider()
        schemas = {s['name']: s for s in provider.get_tool_schemas()}
        for op in ('retention_preview', 'retention_execute', 'retention_receipt'):
            self.assertEqual(set(schemas['memory_' + op]['parameters']['properties']), set(REGISTRY[op].args))
        provider.read_only = True
        self.assertEqual(json.loads(provider.handle_tool_call('memory_retention_execute', {}))['error'], 'evaluation provider is read-only')

    def test_cli_and_mcp_public_replay_chain(self):
        from palimpsest.cli import main
        from adapters import palimpsest_mcp
        row = self.fact()
        def cli(*argv):
            output = io.StringIO()
            with patch.object(sys, 'argv', ['palimpsest', '--db', str(self.path), '--namespace', 'retention-test', '--workspace', 'w', *argv]), contextlib.redirect_stdout(output):
                main()
            return json.loads(output.getvalue())
        # CLI and local stdio are trusted direct-admin boundaries, not a
        # fabricated authenticated principal. Replay stays actor-bound.
        preview = cli('retention-preview', '--now', self.now)
        args = ('retention-execute', '--now', self.now, '--policy-version', 'retention-purge-v1', '--preview-hash', preview['preview_hash'], '--request-id', 'cli-purge', '--confirmed')
        result = cli(*args)
        self.assertEqual(cli(*args), result)
        self.assertTrue(cli('retention-receipt', '--request-id', 'cli-purge')['valid'])
        with patch.object(palimpsest_mcp, 'get_service', return_value=self.service):
            self.assertTrue(palimpsest_mcp.memory_retention_receipt('cli-purge')['valid'])
            next_preview = palimpsest_mcp.memory_retention_preview(self.now)
            self.assertEqual(next_preview['reasons']['already_purged'], 1)
            no_work = palimpsest_mcp.memory_retention_execute(self.now, 'retention-purge-v1', next_preview['preview_hash'], True, 'mcp-purge')
            self.assertEqual(no_work['counts']['local_payloads_purged'], 0)
        self.assertNotIn('Zorblax', json.dumps(self.store.inspect(row['id'])))

    def test_http_authenticated_preview_execute_receipt_and_replay(self):
        from adapters.global_http import serve
        from urllib.request import Request, urlopen
        from urllib.error import HTTPError
        with patch.dict(os.environ, {'PALIMPSEST_NAMESPACE': 'retention-test'}):
            server = serve(self.path, '127.0.0.1', 0, 'synthetic-token', agent='owner', deployment='deploy', workspace='w')
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        def call(op, args):
            req = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch', data=json.dumps({'operation': op, 'args': args}).encode(), headers={'Authorization': 'Bearer synthetic-token', 'Content-Type': 'application/json'})
            with urlopen(req, timeout=5) as response:
                return json.load(response)['result']
        self.fact()
        preview = call('retention_preview', {'now': self.now})
        args = dict(now=self.now, policy_version='retention-purge-v1', preview_hash=preview['preview_hash'], confirmed=True, request_id='http-purge')
        result = call('retention_execute', args)
        self.assertEqual(call('retention_execute', args), result)
        self.assertTrue(call('retention_receipt', {'request_id': 'http-purge'})['valid'])
        self.assertEqual(call('search_hybrid', {'query': 'Zorblax'})['results'], [])
        with self.assertRaises(HTTPError) as caught:
            call('retention_execute', dict(args, workspace='spoof'))
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()


    def test_retained_snapshot_fixture_survives_advanced_wall_clock(self):
        # An expired migration source must not masquerade as a retention pass.
        # Deliberately advance the ambient Store clock past the fixture deadline.
        with patch.object(Store, '_now', return_value='2040-01-01T00:00:00Z'):
            row, vectors, migration, generation = self._vector_migration_with_retained_snapshot(
                'Clockbound migration payload'
            )
            self.assertIn(row['id'], self._migration_previous(vectors))
            preview = self._late_preview()
            self.assertEqual(preview['counts']['eligible'], 0)
            self.assertEqual(preview['retained_evidence']['vector_migration_snapshots'], 1)
            self.assertNotIn('Clockbound', json.dumps(preview))
            # The instance fixture must not replace the class/ambient clock.
            self.assertEqual(Store._now(self.store), '2040-01-01T00:00:00Z')
            self.migration_clock.stop()
            self.assertEqual(self.store._now(), '2040-01-01T00:00:00Z')

    def _vector_migration_with_retained_snapshot(self, content):
        from palimpsest.vector_migration import VectorMigration
        from tests.test_vector_migration import FakeProvider
        # Pin this disposable Store through migration AND rollback. Explicit
        # retention-preview times remain independent; production clocks do not change.
        self.migration_clock = patch.object(
            self.store, '_now', return_value='2026-10-01T00:00:00Z'
        )
        self.migration_clock.start()
        self.addCleanup(self.migration_clock.stop)
        row = self.service.dispatch('remember', dict(content=content, source='user', visibility='workspace'), principal=self.owner)
        row = repair_verified(self.service, row, self.owner)
        # Deadline is still in the future at migration time, so the fact is a
        # migration source; the preview clock below is past it.
        self.service.dispatch('set_retention', dict(fact_id=row['id'], expires_at='2026-11-01T00:00:00Z'), principal=self.owner)
        vectors = SQLiteVectorStore(str(self.path) + '.vectors.sqlite3')
        self.addCleanup(vectors.close)
        vectors.upsert(row['id'], [0, 1], {'namespace': 'retention-test', 'workspace': 'w', 'content': row['content']})
        migration = VectorMigration(self.store, vectors, trusted_local=True)
        provider = FakeProvider()
        plan = migration.dry_run(provider.model_id, 2)
        self.assertEqual(plan['eligible'], 1)
        self.assertEqual(plan['keys'], [row['id']])
        generation = migration.start(plan, provider, approved=True)['id']
        while migration.status(generation)['state'] == 'staging':
            migration.resume(generation, provider, approved=True, batch_size=1)
        migration.commit(generation, approved=True)
        return row, vectors, migration, generation

    def test_vector_snapshot_fixture_keeps_expiry_exclusion_real(self):
        row, vectors, migration, generation = self._vector_migration_with_retained_snapshot('Expiry boundary control')
        self.assertIn(row['id'], self._migration_previous(vectors))
        from tests.test_vector_migration import FakeProvider
        for instant, expected in (('2026-10-31T23:59:59Z', 1),
                                  ('2026-11-01T00:00:00Z', 0),
                                  ('2040-01-01T00:00:00Z', 0)):
            with self.subTest(instant=instant), patch.object(self.store, '_now', return_value=instant):
                self.assertEqual(migration.dry_run(FakeProvider.model_id, 2)['eligible'], expected)
        self.assertIn(row['id'], self._migration_previous(vectors))

    def _late_preview(self):
        return self.service.dispatch('retention_preview', {'now': '2027-01-01T00:00:00Z'}, principal=self.owner)

    def _late_execute(self, preview):
        return self.service.dispatch('retention_execute', dict(now='2027-01-01T00:00:00Z', policy_version='retention-purge-v1', preview_hash=preview['preview_hash'], confirmed=True, request_id='purge'), principal=self.owner)

    def _migration_previous(self, vectors):
        return json.loads(vectors.db.execute('SELECT previous FROM palimpsest_vector_migrations').fetchone()[0])

    def test_vector_migration_history_holds_purge_and_receipt_reports_class(self):
        clean = self.fact('Ancillary clean payload')
        row, vectors, migration, generation = self._vector_migration_with_retained_snapshot('Qwernox migration payload')
        previous = self._migration_previous(vectors)
        self.assertIn(row['id'], previous)
        self.assertIn('Qwernox', json.dumps(previous))
        preview = self._late_preview()
        self.assertEqual(preview['counts']['scoped'], 2)
        self.assertEqual(preview['counts']['eligible'], 1)
        self.assertEqual(preview['reasons']['retained_material'], 1)
        self.assertEqual(preview['retained_evidence']['vector_migration_snapshots'], 1)
        self.assertNotIn('Qwernox', json.dumps(preview))
        self.assertNotIn(row['id'], json.dumps(preview))
        receipt = self._late_execute(preview)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['status'], 'partial_policy_hold')
        self.assertEqual(receipt['retained_evidence']['vector_migration_snapshots'], 1)
        self.assertEqual(receipt['external_vectors'], 'queued_not_certified')
        self.assertEqual(self._late_execute(preview), receipt)
        self.assertNotIn('Qwernox', json.dumps(receipt))
        self.assertNotIn(row['id'], json.dumps(receipt))
        self.assertNotIn('Qwernox', json.dumps(self.store.audit_list()))
        # The held payload and the retained snapshot both remain: no erasure is claimed or performed.
        self.assertEqual(self.store.inspect(row['id'], principal=self.owner)['content'], row['content'])
        self.assertIn(row['id'], self._migration_previous(vectors))
        self.assertEqual(self.store.inspect(clean['id'], principal=self.owner)['content'], '')

    def test_vector_history_retirement_releases_local_hold_but_legacy_target_stays_unknown(self):
        row, vectors, migration, generation = self._vector_migration_with_retained_snapshot('Qwernox retired payload')
        self.assertEqual(self._late_preview()['counts']['eligible'], 0)
        migration.rollback(generation, approved=True)
        self.assertEqual(self._migration_previous(vectors), {})
        released = self._late_preview()
        self.assertEqual(released['counts']['eligible'], 1)
        self.assertEqual(released['retained_evidence']['vector_migration_snapshots'], 0)
        receipt = self._late_execute(released)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['retained_evidence']['vector_migration_snapshots'], 0)
        self.service.research.vector_store = vectors
        worker = self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        self.assertEqual((worker['completed'], worker['pending']), (0, 1))
        self.assertEqual(worker['reason_code'], 'vector_backend_identity_unknown')
        self.assertIsNotNone(vectors.get(row['id']))
        for op in ('search', 'search_hybrid', 'embedding_search'):
            self.assertEqual(self.service.dispatch(op, {'query': 'Qwernox'}, principal=self.owner)['results'], [])
            self.assertEqual(self.service.dispatch(op, {'query': 'Qwernox', 'as_of': '1999-01-01'}, principal=self.owner)['results'], [])
        self.assertEqual(export_facts(self.store), [])
        self.assertNotIn('Qwernox', json.dumps(self.store.inspect(row['id'], principal=self.owner)))
        self.assertNotIn('Qwernox', json.dumps(self.store.audit_list()))
        self.assertTrue(self.store.audit_verify()['valid'])
        with self.store._connection() as db:
            self.assertNotIn('Qwernox', '\n'.join(db.iterdump()))
        # Snapshot retirement is NOT reviewed adoption of an unbound old target.
        self.assertIn('Qwernox', '\n'.join(vectors.db.iterdump()))

    def test_preview_vector_history_scan_is_read_only_and_reports_zero_without_database(self):
        row, vectors, migration, generation = self._vector_migration_with_retained_snapshot('Heldforth vector payload')
        with self.store._connection() as db:
            source_before = '\n'.join(db.iterdump())
        vector_before = '\n'.join(vectors.db.iterdump())
        preview = self.preview()
        with self.store._connection() as db:
            self.assertEqual('\n'.join(db.iterdump()), source_before)
        self.assertEqual('\n'.join(vectors.db.iterdump()), vector_before)
        self.assertEqual(preview['retained_evidence']['vector_migration_snapshots'], 1)
        self.assertNotIn('Heldforth', json.dumps(preview))
        with tempfile.TemporaryDirectory() as clean:
            isolated = Service(Store(Path(clean) / 'memory.db', namespace='retention-test', workspace='w'))
            created = isolated.dispatch('remember', dict(content='Isolated clean payload', source='user', visibility='private'), principal=self.owner)
            isolated.dispatch('set_retention', dict(fact_id=created['id'], expires_at='2000-01-01T00:00:00Z'), principal=self.owner)
            result = isolated.dispatch('retention_preview', dict(now=self.now), principal=self.owner)
            self.assertEqual(result['retained_evidence']['vector_migration_snapshots'], 0)
            self.assertEqual(result['counts']['eligible'], 1)

    def _history_database(self):
        vectors = SQLiteVectorStore(str(self.path) + '.vectors.sqlite3')
        self.addCleanup(vectors.close)
        vectors.db.execute('CREATE TABLE palimpsest_vector_migrations (previous)')
        vectors.db.commit()
        return vectors

    def test_invalid_history_fails_closed_without_content_in_errors_or_writes(self):
        row = self.fact()
        preview = self.preview()
        vectors = self._history_database()
        for invalid in ('Zorblax secret malformed JSON', '[]', 'null', '', None, 42, '[' * 2000):
            with self.subTest(invalid_type=type(invalid).__name__):
                vectors.db.execute('DELETE FROM palimpsest_vector_migrations')
                vectors.db.execute('INSERT INTO palimpsest_vector_migrations VALUES(?)', (invalid,))
                vectors.db.commit()
                for call in (self.preview, lambda: self.execute(preview)):
                    with self.assertRaisesRegex(ValueError, 'history is unreadable') as caught:
                        call()
                    self.assertNotIn('Zorblax', str(caught.exception))
                self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM forget_events').fetchone()[0], 0)

    def test_unknown_configured_history_location_and_corrupt_schema_fail_closed(self):
        row = self.fact()
        preview = self.preview()
        missing = str(Path(self.tmp.name) / 'missing-vectors.db')
        corrupt = Path(self.tmp.name) / 'corrupt-vectors.db'
        corrupt.write_text('Zorblax private corrupt database')
        for path in ('', missing, str(corrupt), self.tmp.name):
            with self.subTest(location=path), patch.dict(os.environ, {'PALIMPSEST_VECTOR_DB': path}):
                for call in (self.preview, lambda: self.execute(preview)):
                    with self.assertRaises(ValueError) as caught:
                        call()
                    self.assertNotIn('Zorblax', str(caught.exception))
                    if path:
                        self.assertNotIn(path, str(caught.exception))
        self.assertFalse(Path(missing).exists())
        vectors = self._history_database()
        vectors.db.execute('ALTER TABLE palimpsest_vector_migrations RENAME COLUMN previous TO private_payload')
        vectors.db.commit()
        with self.assertRaisesRegex(ValueError, 'history is unreadable'):
            self.execute(preview)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])

    def test_duplicate_snapshot_keys_cannot_hide_a_retained_record(self):
        row = self.fact()
        stale = self.preview()
        vectors = self._history_database()
        # A permissive JSON parser would silently keep only the final null.
        previous = '{' + json.dumps(row['id']) + ': ["legacy", "Zorblax"], ' + json.dumps(row['id']) + ': null}'
        vectors.db.execute('INSERT INTO palimpsest_vector_migrations VALUES(?)', (previous,))
        vectors.db.commit()
        for call in (self.preview, lambda: self.execute(stale)):
            with self.assertRaisesRegex(ValueError, 'history is unreadable'):
                call()
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])

    def test_unknown_staging_schema_and_keys_fail_closed(self):
        row = self.fact()
        stale = self.preview()
        vectors = self._history_database()
        vectors.db.execute('CREATE TABLE pm_stage_unknown (key, metadata)')
        for key in (None, '', 42, sqlite3.Binary(b'opaque')):
            with self.subTest(key_type=type(key).__name__):
                vectors.db.execute('DELETE FROM pm_stage_unknown')
                vectors.db.execute('INSERT INTO pm_stage_unknown VALUES(?,?)', (key, 'Zorblax'))
                vectors.db.commit()
                with self.assertRaisesRegex(ValueError, 'history is unreadable'):
                    self.execute(stale)
        vectors.db.execute('DROP TABLE pm_stage_unknown')
        vectors.db.execute('CREATE VIEW pm_stage_unknown AS SELECT 1 AS key')
        vectors.db.commit()
        with self.assertRaisesRegex(ValueError, 'history is unreadable'):
            self.execute(stale)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])

    def test_empty_vector_file_is_unknown_history_not_a_clean_backend(self):
        row = self.fact()
        stale = self.preview()
        vector_path = Path(str(self.path) + '.vectors.sqlite3')
        vector_path.touch()
        for call in (self.preview, lambda: self.execute(stale)):
            with self.assertRaisesRegex(ValueError, 'history is unreadable'):
                call()
        self.assertEqual(vector_path.stat().st_size, 0)
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])

    def test_history_hold_is_not_bypassed_by_explicit_execution_or_replay(self):
        row = self.fact()
        stale = self.preview()
        vectors = self._history_database()
        vectors.db.execute('INSERT INTO palimpsest_vector_migrations VALUES(?)', (json.dumps({row['id']: ['legacy', 'Zorblax payload']}),))
        vectors.db.commit()
        with self.assertRaisesRegex(ValueError, 'preview changed'):
            self.execute(stale)
        held = self.preview()
        self.assertEqual(held['reasons']['retained_material'], 1)
        result = self.execute(held)
        self.assertEqual(result['counts']['local_payloads_purged'], 0)
        self.assertEqual(result['status'], 'partial_policy_hold')
        self.assertEqual(self.execute(held), result)
        self.assertTrue(self.store.retention_receipt('purge', principal=self.owner)['valid'])
        self.assertEqual(self.store.inspect(row['id'])['content'], row['content'])
        self.assertNotIn('Zorblax', json.dumps(result))

    def test_staging_history_counts_only_authorized_scope_and_quotes_table_names(self):
        own = self.fact()
        foreign = Service(Store(self.path, namespace='foreign', workspace='w'))
        other = foreign.dispatch('remember', {'content': 'Foreign secret', 'source': 'user'})
        foreign.dispatch('set_retention', {'fact_id': other['id'], 'expires_at': '2000-01-01'})
        hidden = self.service.dispatch('remember', {'content': 'Hidden secret', 'source': 'user'}, principal=self.other)
        self.service.dispatch('set_retention', {'fact_id': hidden['id'], 'expires_at': '2000-01-01'}, principal=self.other)
        vectors = self._history_database()
        # A quoted identifier and malicious metadata must stay inert data.
        vectors.db.execute('CREATE TABLE "pm_stage_private""; DROP TABLE memories;--" (key TEXT, metadata TEXT)')
        vectors.db.executemany('INSERT INTO "pm_stage_private""; DROP TABLE memories;--" VALUES(?,?)', [(r['id'], 'Zorblax; DROP TABLE memories;--') for r in (own, other, hidden)])
        vectors.db.commit()
        result = self.preview()
        self.assertEqual(result['counts'], {'scoped': 1, 'eligible': 0, 'blocked': 1})
        self.assertEqual(result['retained_evidence']['vector_migration_snapshots'], 1)
        for secret in ('Zorblax', own['id'], other['id'], hidden['id'], 'Foreign', 'Hidden'):
            self.assertNotIn(secret, json.dumps(result))
        receipt = self.execute(result)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 0)
        self.assertEqual(self.store.inspect(own['id'])['content'], own['content'])
        self.assertEqual(foreign.store.inspect(other['id'])['content'], other['content'])

    def test_late_write_after_purge_cycles_correctly_and_replays_are_stable(self):
        """Late-written facts after a purge cycle: new preview required; prior receipts replay unchanged."""
        row1 = self.fact('Xyloph first payload')
        preview1 = self.preview()
        self.assertEqual(preview1['counts']['eligible'], 1)
        receipt1 = self.execute(preview1, request_id='late-write-1')
        self.assertEqual(receipt1['counts']['local_payloads_purged'], 1)
        self.assertEqual(self.store.inspect(row1['id'])['content'], '')

        # Late write: new fact added AFTER first purge completes.
        row2 = self.fact('Xyloph late payload')
        # Original preview hash now stale: scoped/eligible have changed.
        with self.assertRaisesRegex(ValueError, 'preview changed'):
            self.execute(preview1, request_id='late-write-stale')
        # New preview sees row1 as already_purged and row2 as eligible.
        preview2 = self.preview()
        self.assertEqual(preview2['counts']['scoped'], 2)
        self.assertEqual(preview2['counts']['eligible'], 1)
        self.assertEqual(preview2['reasons']['already_purged'], 1)
        self.assertEqual(preview2['reasons']['expired_delete'], 1)
        # Two previews have different hashes because scoped state differs.
        self.assertNotEqual(preview1['preview_hash'], preview2['preview_hash'])
        receipt2 = self.execute(preview2, request_id='late-write-2')
        self.assertEqual(receipt2['counts']['local_payloads_purged'], 1)
        self.assertEqual(self.store.inspect(row2['id'])['content'], '')
        # Original receipt replays exactly and is still valid.
        self.assertEqual(self.execute(preview1, request_id='late-write-1'), receipt1)
        self.assertTrue(self.store.retention_receipt('late-write-1', principal=self.owner)['valid'])
        self.assertTrue(self.store.retention_receipt('late-write-2', principal=self.owner)['valid'])
        # Neither payload should appear in search, audit or receipts.
        for receipt_obj in (receipt1, receipt2):
            self.assertNotIn('Xyloph', json.dumps(receipt_obj))
        self.assertNotIn('Xyloph', json.dumps(self.store.audit_list()))
        for payload in ('Xyloph first payload', 'Xyloph late payload'):
            self.assertEqual(self.store.search(payload, principal=self.owner), [])
        self.assertTrue(self.store.audit_verify()['valid'])

    def test_erasure_scope_and_physical_logical_distinction_in_receipt(self):
        """Receipt explicitly bounds erasure scope; physical persistence is not certified or claimed."""
        row = self.fact('Xyloph bounded erasure payload')
        preview = self.preview()
        receipt = self.execute(preview)
        # Receipt must name its bounded scope explicitly.
        self.assertEqual(receipt['erasure_scope'], 'standalone_local_payload_only')
        # Payload text must not appear in the receipt.
        self.assertNotIn('Xyloph', json.dumps(receipt))
        # The database file still exists: this is logical payload purge, not physical deletion.
        self.assertTrue(self.path.exists())
        # The memory record row persists with empty content and a marked conflict_status.
        with self.store._connection() as db:
            mem = db.execute(
                'SELECT conflict_status, content FROM memories WHERE id=?', (row['id'],)
            ).fetchone()
            self.assertEqual(mem['conflict_status'], 'retention_purged')
            self.assertEqual(mem['content'], '')
            # Provenance metadata intentionally survives: retention_receipts and audit_events.
            self.assertGreater(db.execute('SELECT count(*) FROM retention_receipts').fetchone()[0], 0)
            self.assertGreater(db.execute('SELECT count(*) FROM audit_events').fetchone()[0], 0)

    def test_receipt_verification_scope_and_anchoring_contract(self):
        """Verified receipts declare local audit chain scope and False anchor; external checkpoint is separate."""
        self.fact()
        preview = self.preview()
        self.execute(preview)
        verified = self.service.dispatch('retention_receipt', {'request_id': 'purge'}, principal=self.owner)
        self.assertTrue(verified['valid'])
        # verification_scope documents the local-only boundary explicitly.
        self.assertIn('local_audit_chain', verified['verification_scope'])
        # anchored=False: no external signed checkpoint has been attached.
        # This is not a claim that an external checkpoint is impossible, only that
        # none has been stored here. Adversarial history rewrite requires an
        # external checkpoint for detection.
        self.assertFalse(verified['anchored'])
        # Receipt itself contains the execution snapshot, not live state.
        self.assertIn('receipt', verified)
        self.assertIn('receipt_hash', verified['receipt'])

    def test_no_work_status_means_no_registered_obligations_not_physical_absence(self):
        """local_payload_purge_complete / no_work means no pending registered vector jobs in scope,
        not proof that every external copy is gone.  Receipt still limits to standalone_local_payload_only."""
        # Attach a vector store so the forget_cleanup_process can run.
        vectors = SQLiteVectorStore(str(self.path) + '.vectors.sqlite3')
        self.addCleanup(vectors.close)
        row = self.tracked_fact(vectors, 'Xyloph no-work payload')
        # Known materialization, not discovery-based certification of absence.
        self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        # Preview: pending_vector_jobs=0 because the set_retention job was processed.
        preview = self.preview()
        self.assertEqual(preview['cleanup']['pending_vector_jobs'], 0)
        # Execute: payload update requeues a job via trigger.
        receipt = self.execute(preview)
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['external_vectors'], 'queued_not_certified')
        # Process the requeued job.
        self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        # Final cycle: all jobs done, no eligible records remain.
        complete_preview = self.preview()
        self.assertEqual(complete_preview['cleanup']['pending_vector_jobs'], 0)
        self.assertEqual(complete_preview['counts']['eligible'], 0)
        complete = self.execute(complete_preview, request_id='no-work-final')
        self.assertEqual(complete['status'], 'local_payload_purge_complete')
        self.assertEqual(complete['external_vectors'], 'no_work')
        self.assertEqual(complete['counts']['external_vector_jobs_pending'], 0)
        self.assertEqual(complete['counts']['local_payloads_purged'], 0)
        # no_work means no pending registered jobs in this population.
        # The receipt still bounds itself to standalone_local_payload_only:
        # it does not certify that provider backends, backups, or independent
        # copies have been erased.
        self.assertEqual(complete['erasure_scope'], 'standalone_local_payload_only')
        # Payload is not findable; the record row still exists.
        self.assertEqual(self.store.search('Xyloph no-work payload', principal=self.owner), [])
        self.assertNotIn('Xyloph', json.dumps(complete))
        self.assertTrue(self.store.retention_receipt('no-work-final', principal=self.owner)['valid'])
        self.assertTrue(self.store.audit_verify()['valid'])

    def test_trigger_requeue_after_prior_cleanup_is_counted_in_final_pending_obligations(self):
        """Payload update during execute requeues a previously completed job; receipt counts the new obligation."""
        vectors = SQLiteVectorStore(str(self.path) + '.vectors.sqlite3')
        self.addCleanup(vectors.close)
        row = self.tracked_fact(vectors, 'Xyloph requeue final payload')
        # Process the initial set_retention job so it is complete before retention_execute.
        store_forget_result = self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)
        self.assertEqual(store_forget_result['completed'], 1)
        self.assertIsNone(vectors.get(row['id']))
        # Preview sees no pending jobs (the initial job completed).
        preview = self.preview()
        self.assertEqual(preview['cleanup']['pending_vector_jobs'], 0)
        self.assertEqual(preview['counts']['eligible'], 1)
        # Execute: payload UPDATE triggers requeue of the now-completed vector job.
        receipt = self.execute(preview)
        # Receipt must report the requeued obligation, not falsely certify no_work.
        self.assertEqual(receipt['counts']['local_payloads_purged'], 1)
        self.assertEqual(receipt['counts']['external_vector_jobs_queued'], 1)
        self.assertEqual(receipt['counts']['external_vector_jobs_pending'], 1)
        self.assertEqual(receipt['external_vectors'], 'queued_not_certified')
        self.assertEqual(receipt['status'], 'partial_vector_cleanup_pending')
        # The receipt replay is stable even after the requeued job is processed.
        self.assertEqual(self.service.dispatch('forget_cleanup_process', {}, principal=self.owner)['completed'], 1)
        self.assertEqual(self.execute(preview), receipt)
        # Receipt valid; payload gone; audit chain intact.
        self.assertTrue(self.store.retention_receipt('purge', principal=self.owner)['valid'])
        self.assertEqual(self.store.inspect(row['id'], principal=self.owner)['content'], '')
        self.assertNotIn('Xyloph', json.dumps(receipt))
        self.assertNotIn('Xyloph', json.dumps(self.store.audit_list()))
        self.assertTrue(self.store.audit_verify()['valid'])


if __name__ == '__main__':
    unittest.main()
