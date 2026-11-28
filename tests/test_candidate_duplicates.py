"""Issue 15: conservative review groups, synthetic disposable evidence only."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from contracts.operations import ContractError
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CandidateDuplicateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.svc = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.seq = 0

    def call(self, op='candidate_duplicate_groups', args=None, principal=None):
        return self.svc.dispatch(op, args or {}, principal=principal or self.owner)

    def enqueue(self, text, principal=None, **kwargs):
        return self.call('candidate_enqueue', dict(content=text, source='synthetic', **kwargs), principal)

    def ingest(self, text, principal=None):
        self.seq += 1
        return self.call('ingest_turn', dict(conversation_id='synthetic', session_id='s', turn_id=str(self.seq), content=text), principal)

    def test_exact_and_explicit_preference_paraphrases_link_original_sources(self):
        turns = [self.ingest('remember that I prefer synthetic tea'),
                 self.ingest('remember that My preference is synthetic tea')]
        self.ingest('remember that I prefer synthetic coffee')
        self.ingest('remember that I do not prefer synthetic tea')
        before = [self.store.source_turn_inspect(t['source_turn_id']) for t in turns]
        result = self.call()
        self.assertEqual(result['rules_version'], 'candidate-duplicates-v1')
        self.assertEqual(len(result['groups']), 1)
        group = result['groups'][0]
        self.assertEqual(group['reason'], 'explicit_preference_frame_v1')
        self.assertEqual(group['assessment'], 'likely_duplicate_requires_review')
        self.assertEqual({m['candidate_id'] for m in group['members']}, {t['candidate_id'] for t in turns})
        self.assertEqual({m['source_turn_id'] for m in group['members']}, {t['source_turn_id'] for t in turns})
        for member in group['members']:
            self.assertEqual(member['candidate_link'], {'operation': 'candidate_inspect', 'args': {'id': member['candidate_id']}})
            self.assertEqual(member['evidence']['conversation_id'], 'synthetic')
        self.assertEqual(self.call(), result)
        self.assertEqual([self.store.source_turn_inspect(t['source_turn_id']) for t in turns], before)
        self.assertEqual(self.store.list_facts(), [])
        self.assertTrue(all(self.store.candidate_inspect(t['candidate_id'])['status'] == 'pending' for t in turns))

    def test_contradictions_numbers_negation_and_similar_topics_abstain(self):
        texts = ['I prefer synthetic tea', 'I prefer synthetic coffee',
                 'I do not prefer synthetic tea', 'I prefer synthetic tea at night',
                 'synthetic timeout is 10', 'synthetic timeout is 100',
                 'synthetic project Alpha uses SQLite', 'synthetic project Beta uses SQLite',
                 'I enjoy synthetic tea', 'I like synthetic tea',
                 'synthetic path /A', 'synthetic path /a',
                 'synthetic value 1.0', 'synthetic value 10',
                 'synthetic mode enabled', 'synthetic mode disabled']
        for text in texts:
            self.enqueue(text)
        result = self.call()
        self.assertEqual(result['groups'], [])
        self.assertEqual(result['abstention_reason'], 'no_likely_duplicates_in_window')

    def test_whitespace_only_exact_rule_preserves_punctuation_case_and_values(self):
        first = self.enqueue('synthetic  timeout is 10')
        second = self.enqueue('synthetic timeout is 10')
        self.enqueue('Synthetic timeout is 10')
        self.enqueue('synthetic timeout is 10.')
        group = self.call()['groups'][0]
        self.assertEqual(group['reason'], 'whitespace_exact_v1')
        self.assertEqual({m['candidate_id'] for m in group['members']}, {first['id'], second['id']})

    def test_third_supported_preference_frame_and_case_sensitive_value(self):
        rows = [self.enqueue(text) for text in ['I prefer synthetic tea',
                'I have a preference for synthetic tea', 'my preference is synthetic tea']]
        self.enqueue('My preference is Synthetic tea')
        self.enqueue('My preference is synthetic tea only on weekends')
        result = self.call()
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual({m['candidate_id'] for m in result['groups'][0]['members']}, {row['id'] for row in rows})

    def test_principal_deployment_namespace_workspace_and_direct_partitions(self):
        owners = [self.owner, self.other, Identity('owner', 'other-deploy', 'w')]
        for owner in owners:
            for _ in range(2):
                self.enqueue('synthetic repeated', owner)
        for owner in owners:
            groups = self.call(principal=owner)['groups']
            self.assertEqual(len(groups), 1)
            self.assertTrue(all(self.store.candidate_inspect(m['candidate_id'])['agent'] == owner.agent and self.store.candidate_inspect(m['candidate_id'])['deployment'] == owner.deployment for m in groups[0]['members']))
        self.assertEqual(len(self.store.candidate_duplicate_groups()['groups']), 3)
        for scope in [('other-n', 'w'), ('n', 'other-w')]:
            store = Store(self.path, namespace=scope[0], workspace=scope[1])
            self.assertEqual(store.candidate_duplicate_groups()['groups'], [])
        with self.assertRaises(PermissionError):
            self.store.candidate_duplicate_groups(principal=Identity('owner', 'deploy', 'wrong'))

    def test_receipt_owner_not_mutable_candidate_label_controls_group_visibility(self):
        turns = [self.ingest('remember that synthetic repeated') for _ in range(2)]
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET agent=?,deployment=?', (self.other.agent, self.other.deployment))
        self.assertEqual(self.call(principal=self.other)['groups'], [])
        self.assertEqual(len(self.call()['groups']), 1)
        self.assertEqual({m['source_turn_id'] for m in self.call()['groups'][0]['members']}, {t['source_turn_id'] for t in turns})

    def test_category_claim_type_proposed_scope_are_not_crossed(self):
        self.enqueue('synthetic repeated', category='general')
        self.enqueue('synthetic repeated', category='preference')
        self.ingest('remember that synthetic repeated')
        self.ingest('correct that synthetic repeated')
        self.assertEqual(self.call()['groups'], [])
        one = self.enqueue('synthetic scope')
        two = self.enqueue('synthetic scope')
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET proposed_scope=? WHERE id=?', ('workspace', one['id']))
        self.assertEqual(self.call()['groups'], [])
        self.assertNotEqual(one['id'], two['id'])

    def test_only_pending_unexpired_review_rows_and_no_mutation(self):
        rows = [self.enqueue('synthetic repeated') for _ in range(5)]
        self.call('candidate_approve', {'id': rows[0]['id']})
        self.call('candidate_reject', {'id': rows[1]['id']})
        self.store.candidate_fail(rows[2]['id'], 'synthetic failure')
        with self.store.transaction() as db:
            db.execute("UPDATE semantic_candidates SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (rows[3]['id'],))
            before = '\n'.join(db.iterdump())
        self.assertEqual(self.call()['groups'], [])
        with self.store._connection() as db:
            self.assertEqual('\n'.join(db.iterdump()), before)

    def test_revocation_preserves_review_but_never_grants_promotion_or_new_capture(self):
        turns = [self.ingest('remember that I prefer synthetic tea') for _ in range(2)]
        expected = self.call()
        self.call('capture_consent_set', dict(state='revoked', denied_categories=[], retention='durable', existing_history='separate_erasure', source='user:synthetic', expected_version=0))
        self.assertEqual(self.call(), expected)
        with self.assertRaises(PermissionError):
            self.call('candidate_approve', {'id': turns[0]['candidate_id']})
        self.assertEqual(self.ingest('remember that synthetic new')['status'], 'blocked')
        self.assertEqual(self.store.list_facts(), [])

    def test_redacted_whole_turn_never_enters_groups_and_replay_is_unchanged(self):
        secret = 'remember that I prefer synthetic tea; password=synthetic-not-real-secret'
        for _ in range(2):
            row = self.ingest(secret)
            self.assertEqual(row['status'], 'rejected_secret')
        self.assertEqual(self.call()['groups'], [])
        first = self.ingest('remember that synthetic repeated')
        self.ingest('remember that synthetic repeated')
        expected = self.call()
        replay = self.call('ingest_turn', dict(conversation_id='synthetic', session_id='s', turn_id='3', content='remember that synthetic repeated'))
        self.assertEqual(replay, first)
        self.assertEqual(self.call(), expected)
        self.assertNotIn('synthetic-not-real-secret', json.dumps(expected))

    def test_bounded_deterministic_window_limits_and_restart(self):
        for text in ['synthetic A', 'synthetic A', 'synthetic B', 'synthetic B']:
            self.enqueue(text)
        result = self.call(args={'scan_limit': 3, 'limit': 1})
        self.assertEqual(result['scanned_candidates'], 3)
        self.assertTrue(result['scan_truncated'])
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual(self.call(), Service(Store(self.path, namespace='n', workspace='w'), require_principal=True).dispatch('candidate_duplicate_groups', {}, principal=self.owner))
        limited = self.call(args={'limit': 1})
        self.assertTrue(limited['groups_truncated'])
        for field, bad in [('limit', 0), ('limit', 101), ('limit', True), ('scan_limit', 501), ('scan_limit', '10'), ('scan_limit', None)]:
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                self.call(args={field: bad})

    def test_unknown_ownership_missing_evidence_and_oversize_abstain(self):
        for _ in range(2):
            self.store.candidate_enqueue('synthetic unowned', 'synthetic')
            self.enqueue('x' * 4097)
        self.assertEqual(self.store.candidate_duplicate_groups()['groups'], [])
        rows = [self.enqueue('synthetic missing source') for _ in range(2)]
        with self.store.transaction() as db:
            for row in rows:
                db.execute('UPDATE semantic_candidates SET source_turn_id=? WHERE id=?', ('synthetic-missing', row['id']))
        self.assertEqual(self.call()['groups'], [])

    def test_scope_arguments_and_unauthenticated_service_are_rejected(self):
        for field in ['principal', 'agent', 'deployment', 'workspace', 'namespace', 'actor', 'status']:
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.call(args={field: 'spoof'})
        with self.assertRaises(PermissionError):
            self.svc.dispatch('candidate_duplicate_groups', {})

    def test_maximum_window_and_response_members_are_bounded(self):
        for _ in range(502):
            self.enqueue('synthetic bounded repeated')
        result = self.call(args={'scan_limit': 500, 'limit': 100})
        self.assertEqual(result['scanned_candidates'], 500)
        self.assertTrue(result['scan_truncated'])
        self.assertFalse(result['groups_truncated'])
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual(len(result['groups'][0]['members']), 500)
        self.assertEqual(self.call(args={'scan_limit': 500, 'limit': 100}), result)

    def test_dismissal_hides_only_exact_hash_bound_group_without_changing_candidates(self):
        from contracts.operations import REGISTRY

        spec = REGISTRY['candidate_duplicate_dismiss']
        self.assertTrue(spec.idempotent)
        self.assertIn('request_id', spec.required)
        first = self.enqueue('synthetic exact duplicate')
        second = self.enqueue('synthetic exact duplicate')
        report = self.call()
        group = report['groups'][0]
        before = {row['id']: self.store.candidate_inspect(row['id']) for row in (first, second)}
        with self.assertRaises(ContractError):
            self.call('candidate_duplicate_dismiss', {
                'group_id': group['group_id'], 'rules_version': report['rules_version']})
        dismissed = self.call('candidate_duplicate_dismiss', {
            'group_id': group['group_id'], 'rules_version': report['rules_version'],
            'request_id': 'duplicate-dismiss-1'})
        self.assertEqual(dismissed['group_id'], group['group_id'])
        self.assertEqual(dismissed['member_hashes'], group['member_hashes'])
        self.assertEqual(self.call()['groups'], [])
        self.assertEqual(self.call('candidate_duplicate_dismiss', {
            'group_id': group['group_id'], 'rules_version': report['rules_version'],
            'request_id': 'duplicate-dismiss-1'}), dismissed)
        with self.assertRaises(PermissionError):
            self.call('candidate_duplicate_dismiss', {
                'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'duplicate-dismiss-1'}, self.other)
        self.assertEqual({row['id']: self.store.candidate_inspect(row['id']) for row in (first, second)}, before)
        with self.assertRaises(PermissionError):
            self.call('candidate_duplicate_dismiss', {
                'group_id': 'f' * 64, 'rules_version': report['rules_version'],
                'request_id': 'duplicate-dismiss-1'})
        with self.store._connection() as db:
            audit = db.execute("SELECT count(*) FROM audit_events WHERE operation='candidate_duplicate_dismiss' AND outcome='ok'").fetchone()[0]
        self.assertEqual(audit, 1)

    def test_owner_bound_replay_survives_expiry_and_store_reopen_without_candidate_content(self):
        first = self.enqueue('synthetic retained review result')
        second = self.enqueue('synthetic retained review result')
        report = self.call()
        group = report['groups'][0]
        args = {'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'retained-duplicate-review'}
        dismissed = self.call('candidate_duplicate_dismiss', args)
        with self.store.transaction() as db:
            db.execute("UPDATE semantic_candidates SET expires_at='2000-01-01T00:00:00Z' WHERE id IN (?,?)",
                       (first['id'], second['id']))
        self.assertEqual(self.call()['groups'], [])
        reopened = Store(self.path, namespace='n', workspace='w')
        service = Service(reopened, require_principal=True)
        self.assertEqual(reopened.schema_status()['state'], 'complete')
        self.assertEqual(service.dispatch('candidate_duplicate_groups', {}, principal=self.owner)['groups'], [])
        self.assertEqual(service.dispatch('candidate_duplicate_dismiss', args, principal=self.owner), dismissed)
        with self.assertRaises(PermissionError):
            service.dispatch('candidate_duplicate_dismiss', args, principal=self.other)
        self.assertNotIn('synthetic retained review result', json.dumps(dismissed))
        with reopened._connection() as db:
            retained = db.execute('SELECT member_ids_json,member_hashes_json FROM candidate_duplicate_dismissals WHERE request_id=?',
                                  (args['request_id'],)).fetchone()
            self.assertEqual(sorted(json.loads(retained['member_ids_json'])), sorted([first['id'], second['id']]))

    def test_actual_audit_insert_failure_rolls_back_decision_replay_and_optional_schema(self):
        first = self.enqueue('synthetic audit-failing duplicate')
        second = self.enqueue('synthetic audit-failing duplicate')
        report = self.call()
        group = report['groups'][0]
        with self.store._connection(write=True) as db:
            db.execute("""CREATE TRIGGER fail_duplicate_dismiss_audit
                BEFORE INSERT ON audit_events WHEN NEW.operation='candidate_duplicate_dismiss'
                BEGIN SELECT RAISE(ABORT,'synthetic audit failure'); END""")
        args = {'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'audit-failed-duplicate-dismiss'}
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'synthetic audit failure'):
            self.call('candidate_duplicate_dismiss', args)
        with self.store._connection() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_duplicate_dismissals'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE request_id=?", (args['request_id'],)).fetchone())
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='candidate_duplicate_dismiss'").fetchone()[0], 0)
        self.assertEqual(self.call()['groups'][0]['group_id'], group['group_id'])
        with self.store._connection(write=True) as db:
            db.execute('DROP TRIGGER fail_duplicate_dismiss_audit')
        dismissed = self.call('candidate_duplicate_dismiss', args)
        self.assertEqual(dismissed['member_ids'], sorted([first['id'], second['id']]))
        self.assertEqual(self.store.audit_verify()['valid'], True)
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM audit_events WHERE operation='candidate_duplicate_dismiss' AND outcome='ok'").fetchone()[0], 1)

    def test_dismissal_joins_enclosing_transaction_and_rolls_back_ddl(self):
        self.enqueue('synthetic outer-rollback duplicate')
        self.enqueue('synthetic outer-rollback duplicate')
        group = self.call()['groups'][0]
        args = {'group_id': group['group_id'], 'rules_version': 'candidate-duplicates-v1',
                'request_id': 'outer-rollback-duplicate-dismiss'}
        with self.assertRaisesRegex(RuntimeError, 'rollback enclosing decision'):
            with self.store.transaction():
                self.call('candidate_duplicate_dismiss', args)
                raise RuntimeError('rollback enclosing decision')
        with self.store._connection() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_duplicate_dismissals'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE request_id=?", (args['request_id'],)).fetchone())
        self.assertEqual(self.call()['groups'][0]['group_id'], group['group_id'])

    def test_partial_optional_decision_schema_is_refused_instead_of_repaired(self):
        self.enqueue('synthetic partial-schema duplicate')
        self.enqueue('synthetic partial-schema duplicate')
        group = self.call()['groups'][0]
        with self.store._connection(write=True) as db:
            db.execute('''CREATE TABLE candidate_duplicate_dismissals(
                id TEXT PRIMARY KEY, namespace TEXT NOT NULL, workspace TEXT NOT NULL,
                owner_hash TEXT NOT NULL, reviewer_hash TEXT NOT NULL,
                group_id TEXT NOT NULL, rules_version TEXT NOT NULL,
                member_ids_json TEXT NOT NULL, member_hashes_json TEXT NOT NULL,
                request_id TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                UNIQUE(namespace,workspace,owner_hash,rules_version,group_id),
                UNIQUE(namespace,workspace,request_id))''')
        with self.assertRaisesRegex(ValueError, 'unsafe or incompatible candidate duplicate decision schema'):
            self.call()
        with self.assertRaisesRegex(ValueError, 'unsafe or incompatible candidate duplicate decision schema'):
            self.call('candidate_duplicate_dismiss', {
                'group_id': group['group_id'],
                'rules_version': 'candidate-duplicates-v1',
                'request_id': 'partial-schema-dismiss'})
        with self.store._connection() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='candidate_duplicate_dismissals_no_update'").fetchone())

    def test_missing_decision_schema_with_retained_idempotency_receipt_refuses_replay(self):
        self.enqueue('synthetic missing-schema replay duplicate')
        self.enqueue('synthetic missing-schema replay duplicate')
        report = self.call()
        group = report['groups'][0]
        args = {'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'missing-schema-replay'}
        self.call('candidate_duplicate_dismiss', args)
        with self.store._connection(write=True) as db:
            db.execute('DROP TABLE candidate_duplicate_dismissals')
        with self.assertRaisesRegex(ValueError, 'unsafe or incompatible candidate duplicate decision schema'):
            self.call()
        with self.assertRaisesRegex(ValueError, 'unsafe or incompatible candidate duplicate decision schema'):
            self.call('candidate_duplicate_dismiss', args)

    def test_dismissal_is_owner_bound_and_changed_statement_requires_new_review(self):
        first = self.enqueue('synthetic same statement')
        second = self.enqueue('synthetic same statement')
        report = self.call()
        group = report['groups'][0]
        with self.assertRaises(ValueError):
            self.call('candidate_duplicate_dismiss', {
                'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'other-owner-dismiss'}, self.other)
        self.call('candidate_duplicate_dismiss', {
            'group_id': group['group_id'], 'rules_version': report['rules_version'],
            'request_id': 'owner-dismiss'})
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET content=? WHERE id=?', ('synthetic  same statement', second['id']))
        changed = self.call()
        self.assertEqual(len(changed['groups']), 1)
        self.assertNotEqual(changed['groups'][0]['group_id'], group['group_id'])
        self.assertNotEqual(changed['groups'][0]['member_hashes'], group['member_hashes'])
        self.assertEqual(self.store.candidate_inspect(first['id'])['status'], 'pending')
        self.assertEqual(self.store.candidate_inspect(second['id'])['status'], 'pending')

    def test_dismissal_rejects_expired_or_changed_membership(self):
        first = self.enqueue('synthetic expiring duplicate')
        self.enqueue('synthetic expiring duplicate')
        report = self.call()
        group = report['groups'][0]
        with self.store.transaction() as db:
            db.execute("UPDATE semantic_candidates SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (first['id'],))
        with self.assertRaises(ValueError):
            self.call('candidate_duplicate_dismiss', {
                'group_id': group['group_id'], 'rules_version': report['rules_version'],
                'request_id': 'expired-group-dismiss'})

    def test_explicit_batch_candidates_reuse_canonical_sources_and_group_without_provider_calls(self):
        # Formerly exercised the Mem0 extractor (retired in 0.6.0). The native
        # explicit batch capture produces the same receipt-bound siblings and the
        # duplicate scan must group them without any extraction provider.
        from unittest.mock import patch
        from palimpsest.candidate_capture import propose_candidates
        phrases = iter(['I prefer synthetic tea', 'My preference is synthetic tea'])
        for source in ['synthetic:a', 'synthetic:b']:
            result = propose_candidates(self.store, 'synthetic ordinary prose', source, [next(phrases)], principal=self.owner)
            self.assertEqual(result['enqueued_count'], 1)
        with patch('subprocess.Popen', side_effect=AssertionError('no provider process')), \
             patch('socket.socket.connect', side_effect=AssertionError('no provider network')):
            result = self.call()
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual(result['groups'][0]['reason'], 'explicit_preference_frame_v1')
        self.assertTrue(all(m['source_turn_id'] and m['evidence'] for m in result['groups'][0]['members']))
        self.assertEqual(len(self.store.candidate_list()), 2)
        self.assertEqual(self.store.list_facts(), [])


if __name__ == '__main__':
    unittest.main()
