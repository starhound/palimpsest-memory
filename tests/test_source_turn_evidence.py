"""Issue 12: synthetic, disposable evidence only; no production transcript."""
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class SourceTurnEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='evidence-test', workspace='w')
        self.svc = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.args = dict(conversation_id='c', session_id='s', turn_id='t', content='remember that synthetic Zorblax prefers tea')

    def ingest(self, principal=None, **kw):
        return self.svc.dispatch('ingest_turn', dict(self.args, **kw), principal=principal or self.owner)

    def test_receipt_metadata_and_no_promotion(self):
        result = self.ingest(observed_at='2026-01-01T00:00:00Z')
        evidence = result['evidence']
        for k in ('conversation_id', 'session_id', 'turn_id'):
            self.assertEqual(evidence[k], self.args[k])
        self.assertEqual(evidence['observed_at'], '2026-01-01T00:00:00Z')
        self.assertEqual(evidence['actor'], 'owner:deploy')
        self.assertEqual(evidence['content_hash'], hashlib.sha256(self.args['content'].encode()).hexdigest())
        self.assertEqual(evidence['redaction'], 'none')
        self.assertEqual(evidence['extractor_version'], 'explicit-v1')
        self.assertEqual(evidence['retention'], 'durable')
        self.assertEqual(self.store.list_facts(), [])
        # Receipts are metadata, not an alternate plaintext recall surface.
        self.assertNotIn('Zorblax', json.dumps(result))

    def test_unkeyed_replay_is_original_after_candidate_changes_and_restart(self):
        first = self.ingest()
        self.svc.dispatch('candidate_reject', {'id': first['candidate_id']}, principal=self.owner)
        restarted = Service(Store(self.path, namespace='evidence-test', workspace='w'), require_principal=True)
        self.assertEqual(restarted.dispatch('ingest_turn', self.args, principal=self.owner), first)
        self.assertEqual(self.ingest(request_id='new-key'), first)

    def test_changed_effective_payload_conflicts_without_request_key(self):
        self.ingest(observed_at='2026-01-01T00:00:00Z')
        for change in (dict(content='different synthetic content'), dict(observed_at='2026-01-02T00:00:00Z'), dict(extractor_version='explicit-v2')):
            with self.subTest(change=change), self.assertRaises(IdempotencyConflict):
                self.ingest(**dict({'observed_at': '2026-01-01T00:00:00Z'}, **change))
        with self.assertRaises(IdempotencyConflict):
            self.ingest()  # omitted observation differs from explicit supplied observation

    def test_principal_request_key_and_identity_do_not_leak(self):
        self.ingest(request_id='same-key')
        for change in ({}, {'request_id': 'same-key'}, {'request_id': 'new-key'}):
            with self.subTest(change=change), self.assertRaises(IdempotencyConflict):
                self.ingest(principal=self.other, **change)
        # Colon-delimited display actors must not collapse distinct principals.
        a = Identity('a:b', 'c', 'w')
        b = Identity('a', 'b:c', 'w')
        self.ingest(principal=a, turn_id='colon')
        with self.assertRaises(IdempotencyConflict):
            self.ingest(principal=b, turn_id='colon')

    def test_cross_session_conversation_scope_and_workspace_isolation(self):
        first = self.ingest()
        for change in (dict(session_id='s2'), dict(conversation_id='c2')):
            self.assertNotEqual(self.ingest(**change)['source_turn_id'], first['source_turn_id'])
        for ns, ws in (('other', 'w'), ('evidence-test', 'elsewhere')):
            foreign = Service(Store(self.path, namespace=ns, workspace=ws), require_principal=True)
            p = Identity('owner', 'deploy', ws)
            with self.assertRaises(IdempotencyConflict):
                # A globally reused request key cannot cross scopes.
                self.ingest(request_id='scoped')
                foreign.dispatch('ingest_turn', dict(self.args, request_id='scoped'), principal=p)
            result = foreign.dispatch('ingest_turn', self.args, principal=p)
            self.assertNotEqual(result['source_turn_id'], first['source_turn_id'])
        with self.assertRaises(PermissionError):
            self.ingest(principal=Identity('owner', 'deploy', 'wrong'))

    def test_ids_are_bounded_opaque_tokens_not_normalized(self):
        for field in ('conversation_id', 'session_id', 'turn_id'):
            for bad in ('', ' ', ' c', 'c ', 'a\nb', 'a\x00b', 'a\u202eb', 'x' * 513, 1, None, True):
                with self.subTest(field=field, bad=repr(bad)), self.assertRaises(ValueError):
                    self.ingest(**{field: bad})
        self.assertNotEqual(self.ingest(turn_id='T')['source_turn_id'], self.ingest(turn_id='t')['source_turn_id'])

    def test_invalid_time_and_policy_fail_before_persistence(self):
        for field, values in {'observed_at': ['2026-02-30T00:00:00Z', 'yesterday', '', '2026-01-01', '2026-01-01T00:00:00', 1], 'retention': ['delete', 'ephemeral', '', None], 'extractor_version': ['', ' v1', 'v1\n', None], 'request_id': ['', 2]}.items():
            for bad in values:
                with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                    self.ingest(**{field: bad})
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 0)

    def test_source_and_receipt_are_append_only(self):
        self.ingest()
        for table in ('source_turns', 'source_turn_receipts'):
            for statement in (f'DELETE FROM {table}', f'UPDATE {table} SET ' + ('actor=actor' if table == 'source_turns' else 'receipt_json=receipt_json'), f'INSERT OR REPLACE INTO {table} SELECT * FROM {table}'):
                with self.subTest(sql=statement), self.assertRaises(sqlite3.IntegrityError):
                    with self.store._connection(write=True) as db:
                        db.execute(statement)

    def test_secret_turn_replay_stays_redacted_everywhere(self):
        secret = 'synthetic-secret-value'
        result = self.ingest(content='remember that password=' + secret, request_id='secret')
        self.assertEqual(result['status'], 'rejected_secret')
        self.assertIsNone(result['candidate_id'])
        self.assertEqual(result['evidence']['redaction'], 'secret_detected')
        self.assertEqual(self.ingest(content='remember that password=' + secret), result)
        with self.store._connection() as db:
            self.assertNotIn(secret, '\n'.join(db.iterdump()))
        with self.assertRaises(IdempotencyConflict):
            self.ingest(content='remember that password=changed-synthetic-secret')

    def test_retention_holds_evidence_and_fact_not_claimed_erased(self):
        first = self.ingest()
        approved = self.svc.dispatch('candidate_approve', {'id': first['candidate_id']}, principal=self.owner)
        self.svc.dispatch('set_retention', {'fact_id': approved['memory_id'], 'expires_at': '2000-01-01'}, principal=self.owner)
        preview = self.svc.dispatch('retention_preview', {'now': '2026-01-01T00:00:00Z'}, principal=self.owner)
        self.assertEqual(preview['reasons']['retained_material'], 1)
        result = self.svc.dispatch('retention_execute', dict(now=preview['now'], policy_version=preview['policy_version'], preview_hash=preview['preview_hash'], confirmed=True, request_id='purge'), principal=self.owner)
        self.assertEqual(result['status'], 'partial_policy_hold')
        self.assertEqual(result['counts']['local_payloads_purged'], 0)
        self.assertEqual(self.ingest(), first)

    def test_foreign_principal_cannot_read_or_promote_source_candidate(self):
        first = self.ingest()
        self.assertEqual(self.svc.dispatch('candidate_list', {}, principal=self.other)['results'], [])
        for op in ('candidate_inspect', 'candidate_approve', 'candidate_reject', 'candidate_retry'):
            with self.subTest(op=op), self.assertRaises(PermissionError):
                self.svc.dispatch(op, {'id': first['candidate_id']}, principal=self.other)
        with self.assertRaises(PermissionError):
            self.store.source_turn_inspect(first['source_turn_id'], principal=self.other)
        self.svc.dispatch('candidate_approve', {'id': first['candidate_id'], 'request_id': 'approve'}, principal=self.owner)
        with self.assertRaises((PermissionError, IdempotencyConflict)):
            self.svc.dispatch('candidate_approve', {'id': first['candidate_id'], 'request_id': 'approve'}, principal=self.other)

    def test_concurrent_replays_append_once(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.ingest(), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        with self.store._connection() as db:
            for table in ('source_turns', 'source_turn_receipts', 'semantic_candidates'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='ingest_turn' AND outcome='ok'").fetchone()[0], 1)

    def test_concurrent_changed_payload_has_one_winner(self):
        def capture(i):
            try:
                return self.ingest(content='synthetic payload ' + str(i))
            except IdempotencyConflict:
                return None
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(capture, range(4)))
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        source = self.store.source_turn_inspect(winners[0]['source_turn_id'])
        self.assertEqual(self.ingest(content=source['redacted_content']), winners[0])

    def test_candidate_filter_precedes_limit_and_deployment_is_part_of_owner(self):
        first = self.ingest()
        self.ingest(principal=self.other, turn_id='foreign')
        listed = self.svc.dispatch('candidate_list', {'limit': 1}, principal=self.owner)['results']
        self.assertEqual([r['id'] for r in listed], [first['candidate_id']])
        other_deployment = Identity('owner', 'other-deploy', 'w')
        with self.assertRaises(IdempotencyConflict):
            self.ingest(principal=other_deployment)
        self.assertEqual(self.svc.dispatch('candidate_list', {}, principal=other_deployment)['results'], [])

    def test_direct_capture_uses_same_ledger_and_actor_binding(self):
        first = self.store.ingest_turn(**self.args, request_id='local')
        self.assertEqual(self.store.ingest_turn(**self.args), first)
        self.assertEqual(Service(self.store).dispatch('ingest_turn', self.args), first)
        with self.assertRaises(IdempotencyConflict):
            self.store.ingest_turn(**self.args, actor='different-local')
        with self.assertRaises(IdempotencyConflict):
            self.ingest()

    def test_explicit_batch_source_capture_keeps_authenticated_owner(self):
        # Formerly the Mem0 extractor path (retired in 0.6.0); the native explicit
        # batch capture must bind the receipt to the authenticated principal and
        # ignore caller-supplied agent/deployment spoofing in exactly the same way.
        from contracts.operations import RetiredOperation
        with self.assertRaises(RetiredOperation):
            self.svc.dispatch('mem0_extract_candidates', dict(content='synthetic ordinary input', source='synthetic:turn'), principal=self.owner)
        result = self.svc.dispatch('candidate_propose_batch', dict(content='synthetic ordinary input', source='synthetic:turn', session='explicit-session',
                                                                  facts=['synthetic extracted preference'], agent='spoof', deployment='spoof'), principal=self.owner)
        row = result['candidates'][0]
        source = self.store.source_turn_inspect(result['source_turn_id'], principal=self.owner)
        self.assertEqual(source['actor'], 'owner:deploy')
        self.assertEqual((row['agent'], row['deployment']), ('owner', 'deploy'))
        self.assertEqual(self.svc.dispatch('candidate_inspect', {'id': row['id']}, principal=self.owner)['id'], row['id'])
        with self.assertRaises(PermissionError):
            self.svc.dispatch('candidate_inspect', {'id': row['id']}, principal=self.other)
        self.assertEqual(self.store.list_facts(), [])

    def test_worker_and_source_link_enqueue_cannot_bypass_principal(self):
        first = self.ingest()
        self.assertEqual(self.svc.dispatch('candidate_worker_run', {}, principal=self.other), [])
        self.assertIsNone(self.store.candidate_inspect(first['candidate_id'])['embedding'])
        with self.assertRaises(PermissionError):
            self.svc.dispatch('candidate_enqueue', dict(content='forged', source='test', source_turn_id=first['source_turn_id']), principal=self.other)

    def test_original_receipt_survives_approval_forget_and_worker(self):
        first = self.ingest(request_id='original')
        self.svc.dispatch('candidate_worker_run', {}, principal=self.owner)
        approved = self.svc.dispatch('candidate_approve', {'id': first['candidate_id']}, principal=self.owner)
        self.svc.dispatch('forget', {'id': approved['memory_id']}, principal=self.owner)
        self.assertEqual(self.ingest(request_id='original'), first)
        self.assertEqual(self.ingest(), first)
        self.assertEqual(self.svc.dispatch('search', {'query': 'Zorblax'}, principal=self.owner)['results'], [])

    def test_legacy_evidence_is_not_rewritten_or_given_an_invented_receipt(self):
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO source_turns(id,namespace,workspace,conversation_id,session_id,turn_id,actor,observed_at,content_hash,redacted_content,retention,extractor_version,status,redaction) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       ('legacy', 'evidence-test', 'w', 'c', 's', 't', 'owner:deploy', '2026-01-01T00:00:00Z', hashlib.sha256(self.args['content'].encode()).hexdigest(), self.args['content'], 'durable', 'explicit-v1', 'ignored', 'none'))
        before = self.store.source_turn_inspect('legacy')
        with self.assertRaises(IdempotencyConflict):
            self.ingest()
        self.assertEqual(self.store.source_turn_inspect('legacy'), before)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turn_receipts').fetchone()[0], 0)

    def test_effective_defaults_and_ordinary_negative_turn_replay(self):
        first = self.ingest()
        self.assertEqual(self.ingest(retention='durable', extractor_version='explicit-v1', observed_at=None), first)
        for i, text in enumerate(('synthetic ordinary prose', 'do not remember that synthetic text', 'remember "quoted synthetic text"')):
            row = self.ingest(turn_id='ignored-' + str(i), content=text)
            self.assertEqual(row['status'], 'ignored')
            self.assertIsNone(row['candidate_id'])
            self.assertEqual(self.ingest(turn_id='ignored-' + str(i), content=text), row)

    def test_audit_replay_and_candidate_insert_failure_roll_back(self):
        for table in ('audit_events', 'requests', 'semantic_candidates'):
            with self.subTest(table=table):
                with self.store._connection(write=True) as db:
                    db.execute(f"CREATE TRIGGER fail_insert BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    self.ingest(request_id='atomic')
                with self.store._connection(write=True) as db:
                    for target in ('source_turns', 'source_turn_receipts', 'semantic_candidates', 'requests'):
                        self.assertEqual(db.execute('SELECT count(*) FROM ' + target).fetchone()[0], 0)
                    db.execute('DROP TRIGGER fail_insert')

    def test_atomic_receipt_candidate_and_audit_failure_rollback(self):
        with self.store._connection(write=True) as db:
            db.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON source_turn_receipts BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ingest(request_id='atomic')
        with self.store._connection() as db:
            for table in ('source_turns', 'source_turn_receipts', 'semantic_candidates', 'requests'):
                self.assertEqual(db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
