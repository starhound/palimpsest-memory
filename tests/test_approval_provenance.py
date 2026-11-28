"""Issue 17 approval boundaries on disposable synthetic evidence only."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict, ContractPermissionError
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class ApprovalProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.receipt = self.service.dispatch('ingest_turn', dict(conversation_id='c', session_id='s', turn_id='t', content='remember that maybe I prefer synthetic tea'), principal=self.owner)
        self.id = self.receipt['candidate_id']

    def approve(self, **args):
        return self.service.dispatch('candidate_approve', dict(id=self.id, **args), principal=self.owner)

    def mutate(self, **fields):
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET ' + ','.join(k+'=?' for k in fields) + ' WHERE id=?', (*fields.values(), self.id))

    def test_mutable_scope_owner_content_and_source_cannot_override_receipt(self):
        for fields in [dict(proposed_scope='global'), dict(agent='other'), dict(deployment='other'), dict(content='forged synthetic claim'), dict(claim_type='fact'), dict(source_turn_id=None), dict(source='detached')]:
            with self.subTest(fields=fields):
                original = self.store.candidate_inspect(self.id)
                self.mutate(**fields)
                with self.assertRaises(PermissionError):
                    self.approve()
                self.mutate(**{key: original[key] for key in fields})
        self.assertEqual(self.store.list_facts(), [])

    def test_foreign_unlinked_candidate_decisions_and_replays_do_not_leak(self):
        row = self.service.dispatch('candidate_enqueue', dict(content='synthetic private proposal', source='manual'), principal=self.owner)
        args = dict(id=row['id'], request_id='manual-key')
        first = self.service.dispatch('candidate_approve', args, principal=self.owner)
        self.assertEqual(first['visibility'], 'workspace')
        for operation in ['candidate_inspect', 'candidate_approve', 'candidate_reject', 'candidate_retry']:
            with self.subTest(operation=operation), self.assertRaises(PermissionError):
                self.service.dispatch(operation, args if operation != 'candidate_inspect' else {'id': row['id']}, principal=self.other)
        self.assertEqual(self.service.dispatch('candidate_list', {}, principal=self.other)['results'], [])

    def test_actor_namespace_workspace_bound_replay_and_single_immutable_event(self):
        first = self.approve(request_id='approval-key')
        restarted = Service(Store(self.path, namespace='n', workspace='w'), require_principal=True)
        self.assertEqual(restarted.dispatch('candidate_approve', dict(id=self.id, request_id='approval-key'), principal=self.owner), first)
        for principal in [self.other, Identity('owner', 'different', 'w'), Identity('owner', 'deploy', 'different')]:
            with self.assertRaises(PermissionError):
                restarted.dispatch('candidate_approve', dict(id=self.id, request_id='approval-key'), principal=principal)
        with self.store._connection() as db:
            events = db.execute('SELECT * FROM promotion_events').fetchall()
            self.assertEqual(len(events), 1)
            event = dict(events[0])
            self.assertEqual((event['candidate_id'], event['source_turn_id'], event['memory_id']), (self.id, self.receipt['source_turn_id'], first['memory_id']))
            self.assertEqual(json.loads(event['actor']), ['principal', 'owner', 'deploy', 'w'])
            self.assertEqual((event['namespace'], event['workspace'], event['scope']), ('n', 'w', 'workspace'))
        for sql in ['UPDATE promotion_events SET actor="forged"', 'DELETE FROM promotion_events', 'INSERT OR REPLACE INTO promotion_events SELECT * FROM promotion_events']:
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError), self.store.transaction() as db:
                db.execute(sql)
        other = Service(Store(self.path, namespace='other', workspace='w'), require_principal=True)
        with self.assertRaises((KeyError, PermissionError)):
            other.dispatch('candidate_approve', dict(id=self.id, request_id='approval-key'), principal=self.owner)

    def test_detachment_before_cached_replay_and_sibling_source_borrowing_rejected(self):
        self.approve(request_id='approval-key')
        self.mutate(source_turn_id=None)
        with self.assertRaises(PermissionError):
            self.approve(request_id='approval-key')
        self.mutate(source_turn_id=self.receipt['source_turn_id'])
        sibling = self.service.dispatch('candidate_enqueue', dict(content='unattributed synthetic sibling', source='manual', source_turn_id=self.receipt['source_turn_id']), principal=self.owner)
        with self.assertRaises(PermissionError):
            self.service.dispatch('candidate_approve', {'id': sibling['id']}, principal=self.owner)

    def test_direct_store_with_principal_checks_original_owner(self):
        with self.assertRaises(PermissionError):
            self.store.candidate_approve(self.id, principal=self.other)
        result = self.store.candidate_approve(self.id, principal=self.owner, request_id='direct-key')
        self.assertEqual(result, self.store.candidate_approve(self.id, principal=self.owner, request_id='direct-key'))
        self.assertEqual(self.service.dispatch('candidate_approve', dict(id=self.id, request_id='direct-key'), principal=self.owner), result)

    def test_approval_and_audit_rollback_together(self):
        self.service.security.provision('owner', 'deploy', 'w', 'read-write', token='synthetic-atomic-token')
        self.owner = self.service.security.authenticate('synthetic-atomic-token')
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER synthetic_failure BEFORE INSERT ON audit_events WHEN NEW.operation='candidate_approve' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.approve(request_id='failed-key')
        self.assertEqual(self.store.candidate_inspect(self.id)['status'], 'pending')
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE request_id='failed-key'").fetchone()[0], 0)
        self.assertEqual(self.store.list_facts(), [])

    def test_mcp_real_wrapper_requires_server_principal_and_replays_through_bound_service(self):
        from adapters import palimpsest_mcp as mcp
        with patch.object(mcp, 'get_service', return_value=self.service):
            with self.assertRaises(ContractPermissionError):
                mcp.semantic_candidate_approve(self.id)
        class BoundService:
            def __init__(bound, principal):
                bound.principal = principal
            def dispatch(bound, operation, args):
                return self.service.dispatch(operation, args, principal=bound.principal)
        with patch.object(mcp, 'get_service', return_value=BoundService(self.owner)):
            first = mcp.semantic_candidate_approve(self.id, request_id='mcp-key')
            self.assertEqual(mcp.semantic_candidate_approve(self.id, request_id='mcp-key'), first)
            with self.assertRaises(TypeError):
                mcp.semantic_candidate_approve(self.id, workspace='global')
        with patch.object(mcp, 'get_service', return_value=BoundService(self.other)):
            with self.assertRaises(PermissionError):
                mcp.semantic_candidate_approve(self.id, request_id='mcp-key')
        self.mutate(source_turn_id=None)
        with patch.object(mcp, 'get_service', return_value=BoundService(self.owner)):
            with self.assertRaises(PermissionError):
                mcp.semantic_candidate_approve(self.id, request_id='mcp-key')

    def test_http_unauthorized_scope_widening_replay_and_detachment(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        receipt = call('ingest_turn', harness.args)[1]['result']
        args = dict(id=receipt['candidate_id'], request_id='http-approval-key')
        self.assertEqual(call('candidate_approve', args, token='unknown')[0], 401)
        self.assertEqual(call('candidate_approve', args, token='synthetic-reader-token')[0], 403)
        for field in ['workspace', 'namespace', 'principal', 'agent', 'deployment', 'visibility', 'source_turn_id', 'proposed_scope']:
            self.assertIn(call('candidate_approve', dict(args, **{field: 'global'}))[0], (400, 403))
        first = call('candidate_approve', args)
        self.assertEqual(first[0], 200)
        self.assertEqual(call('candidate_approve', args), first)
        status, response = call('candidate_approve', args, token='synthetic-other-token')
        self.assertEqual(status, 403)
        self.assertNotIn(first[1]['result']['memory_id'], json.dumps(response))
        self.assertNotIn('synthetic tea', json.dumps(response))
        with service.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET source_turn_id=NULL WHERE id=?', (args['id'],))
        self.assertEqual(call('candidate_approve', args)[0], 403)


    def test_result_fact_attachment_requires_matching_promotion_event(self):
        foreign = self.store.remember('unrelated synthetic fact', 'test')['id']
        self.mutate(memory_id=foreign)
        with self.assertRaises(PermissionError):
            self.approve()
        self.mutate(memory_id=None)
        first = self.approve(request_id='attachment-key')
        self.mutate(memory_id=foreign)
        with self.assertRaises(PermissionError):
            self.approve(request_id='attachment-key')
        self.mutate(memory_id=first['memory_id'])
        self.assertEqual(self.approve(request_id='attachment-key'), first)

    def test_replay_changed_payload_and_legacy_unbound_key_fail_closed(self):
        first = self.approve(request_id='bound-key')
        for changes in [dict(source='new-label'), dict(category='general')]:
            with self.assertRaises(IdempotencyConflict):
                self.approve(request_id='bound-key', **changes)
        import hashlib
        legacy_payload = dict(id=self.id, source=None, category=None)
        digest = hashlib.sha256(json.dumps(legacy_payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.store.transaction() as db:
            db.execute('INSERT INTO requests(request_id,operation,payload_hash,result_json) VALUES(?,?,?,?)', ('legacy-key', 'candidate_approve', digest, json.dumps(first)))
        with self.assertRaises(IdempotencyConflict):
            self.approve(request_id='legacy-key')
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 1)

    def test_original_source_owner_mismatch_never_borrows_authenticated_actor(self):
        other_receipt = self.service.dispatch('ingest_turn', dict(conversation_id='other-c', session_id='s', turn_id='t', content='remember that confidential synthetic owner claim'), principal=self.other)
        self.mutate(source_turn_id=other_receipt['source_turn_id'])
        with self.assertRaises(PermissionError):
            self.approve()
        self.assertEqual(self.store.list_facts(), [])
        sibling = self.store.candidate_enqueue('synthetic sibling', 'manual', agent='owner', deployment='deploy', source_turn_id=other_receipt['source_turn_id'])
        with self.assertRaises(PermissionError):
            self.service.dispatch('candidate_approve', {'id': sibling['id']}, principal=self.owner)


if __name__ == '__main__':
    unittest.main()
