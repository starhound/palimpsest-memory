"""Issue 163: approved captures are provenance-bound source evidence.

An authenticated ingest_turn -> candidate_approve promotion whose candidate is
bound by its immutable capture receipt must be recallable without a separate
provenance_repair. Unlinked proposals and ordinary remember rows keep their
explicit legacy state. Disposable synthetic SQLite only.
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CaptureProvenanceBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')

    def capture(self, content='remember that Quillbark prefers synthetic tea', turn='t', principal=None):
        return self.service.dispatch('ingest_turn', dict(conversation_id='c', session_id='s', turn_id=turn, content=content),
                                     principal=principal or self.owner)

    def approve(self, candidate_id, principal=None, **args):
        return self.service.dispatch('candidate_approve', dict(id=candidate_id, **args), principal=principal or self.owner)

    def memory_row(self, memory_id):
        with self.store._connection() as db:
            return dict(db.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone())

    def recall(self, query, principal=None, operation='search'):
        return self.service.dispatch(operation, {'query': query}, principal=principal or self.owner)

    def revoke(self):
        self.store.capture_consent_set('revoked', [], 'durable', 'retain', 'user:settings', 0, principal=self.owner)

    def test_authenticated_approved_capture_is_verified_and_recallable_without_repair(self):
        receipt = self.capture()
        approved = self.approve(receipt['candidate_id'])
        self.assertEqual((approved['status'], approved['visibility']), ('approved', 'workspace'))
        row = self.memory_row(approved['memory_id'])
        self.assertEqual(row['provenance_status'], 'verified')
        self.assertIn(row['provenance_complete'], (1, '1'))
        self.assertEqual(row['provenance_ref'], 'turn:' + receipt['source_turn_id'])
        self.assertEqual(row['provenance_hash'], receipt['candidate']['content_hash'])
        self.assertEqual(row['provenance_version'], receipt['receipt_version'])
        self.assertEqual((row['owner_agent'], row['owner_deployment'], row['visibility']), ('owner', 'deploy', 'workspace'))
        classification = self.service.dispatch('provenance_inspect', {'id': approved['memory_id']}, principal=self.owner)
        self.assertEqual((classification['status'], classification['classification'], classification['eligible']),
                         ('verified', 'verified', True))
        for operation in ('search', 'search_hybrid'):
            with self.subTest(operation=operation):
                response = self.recall('Quillbark synthetic tea', operation=operation)
                self.assertEqual(response['retrieval_status'], 'supported')
                self.assertEqual([r['id'] for r in response['results']], [approved['memory_id']])
        # No second repair is required or applied: verified rows are not repairable.
        repair = self.service.dispatch('provenance_repair', {'id': approved['memory_id'], 'user_confirmed': True}, principal=self.owner)
        self.assertFalse(repair['repair_applied'])
        self.assertEqual(repair['classification'], 'verified')
        self.assertEqual(self.memory_row(approved['memory_id'])['provenance_ref'], 'turn:' + receipt['source_turn_id'])

    def test_unlinked_proposals_and_ordinary_remember_are_not_promoted_to_verified(self):
        proposal = self.service.dispatch('candidate_enqueue', dict(content='Quillbark unlinked synthetic proposal', source='manual'), principal=self.owner)
        approved = self.approve(proposal['id'])
        row = self.memory_row(approved['memory_id'])
        self.assertEqual((row['provenance_status'], row['provenance_ref'], row['provenance_hash'], row['provenance_version']),
                         ('legacy', None, None, None))
        self.assertEqual(self.recall('Quillbark unlinked proposal')['results'], [])
        plain = self.store.remember('Quillbark ordinary synthetic prose', 'test')
        self.assertEqual(self.memory_row(plain['id'])['provenance_status'], 'legacy')
        self.assertEqual(self.recall('Quillbark ordinary prose')['results'], [])
        # Ordinary prose turns never produce candidates, let alone memories.
        plain_turn = self.capture(content='Quillbark likes ordinary synthetic prose', turn='plain')
        self.assertEqual((plain_turn['status'], plain_turn['candidate_id']), ('ignored', None))
        self.assertEqual(len(self.store.list_facts()), 2)

    def test_replay_returns_exact_original_approval_without_second_promotion(self):
        receipt = self.capture()
        first = self.approve(receipt['candidate_id'], request_id='approval-key')
        before = self.memory_row(first['memory_id'])
        self.assertEqual(self.approve(receipt['candidate_id'], request_id='approval-key'), first)
        restarted = Service(Store(self.path, namespace='n', workspace='w'), require_principal=True)
        self.assertEqual(restarted.dispatch('candidate_approve', dict(id=receipt['candidate_id'], request_id='approval-key'), principal=self.owner), first)
        # An unkeyed re-approval reports the existing promotion (candidate row
        # shape, pre-existing contract) and never promotes or rebinds again.
        again = self.approve(receipt['candidate_id'])
        self.assertEqual((again['status'], again['memory_id']), ('approved', first['memory_id']))
        with self.assertRaises(IdempotencyConflict):
            self.approve(receipt['candidate_id'], request_id='approval-key', source='new-label')
        self.assertEqual(self.memory_row(first['memory_id']), before)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE provenance_ref=?", ('turn:' + receipt['source_turn_id'],)).fetchone()[0], 1)
        self.assertEqual(self.service.dispatch('ingest_turn', dict(conversation_id='c', session_id='s', turn_id='t', content='remember that Quillbark prefers synthetic tea'), principal=self.owner), receipt)

    def test_revoked_consent_refuses_promotion_and_binds_nothing(self):
        receipt = self.capture()
        self.revoke()
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.approve(receipt['candidate_id'])
        self.assertEqual(self.store.list_facts(), [])
        self.assertEqual(self.store.candidate_inspect(receipt['candidate_id'])['status'], 'pending')
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories WHERE provenance_status='verified'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 0)

    def test_tampered_or_borrowed_evidence_is_refused_not_verified(self):
        receipt = self.capture()
        foreign = self.capture(content='remember that Quillbark confidential synthetic claim', turn='foreign', principal=self.other)
        original = self.store.candidate_inspect(receipt['candidate_id'])
        for fields in [dict(content='forged synthetic claim'), dict(source_turn_id=None), dict(source_turn_id=foreign['source_turn_id']),
                       dict(agent='other'), dict(proposed_scope='global'), dict(source='detached')]:
            with self.subTest(fields=fields):
                with self.store.transaction() as db:
                    db.execute('UPDATE semantic_candidates SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?', (*fields.values(), receipt['candidate_id']))
                with self.assertRaises(PermissionError):
                    self.approve(receipt['candidate_id'])
                with self.store.transaction() as db:
                    db.execute('UPDATE semantic_candidates SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?', (*[original[k] for k in fields], receipt['candidate_id']))
        with self.assertRaises(PermissionError):
            self.approve(receipt['candidate_id'], principal=self.other)
        sibling = self.service.dispatch('candidate_enqueue', dict(content='Quillbark synthetic sibling', source='manual', source_turn_id=receipt['source_turn_id']), principal=self.owner)
        with self.assertRaises(PermissionError):
            self.approve(sibling['id'])
        self.assertEqual(self.store.list_facts(), [])
        self.assertEqual(self.recall('Quillbark synthetic')['results'], [])
        # The untouched original still promotes with bound provenance afterwards.
        approved = self.approve(receipt['candidate_id'])
        self.assertEqual(self.memory_row(approved['memory_id'])['provenance_status'], 'verified')

    def test_private_scope_and_actor_binding_survive_promotion(self):
        receipt = self.capture()
        approved = self.approve(receipt['candidate_id'])
        self.assertEqual([r['id'] for r in self.recall('Quillbark synthetic tea')['results']], [approved['memory_id']])
        elsewhere = Service(Store(self.path, namespace='n', workspace='elsewhere'), require_principal=True)
        self.assertEqual(elsewhere.dispatch('search', {'query': 'Quillbark synthetic tea'}, principal=Identity('owner', 'deploy', 'elsewhere'))['results'], [])
        with self.assertRaises((PermissionError, ValueError, KeyError)):
            elsewhere.dispatch('provenance_inspect', {'id': approved['memory_id']}, principal=Identity('owner', 'deploy', 'elsewhere'))
        with self.store._connection() as db:
            event = dict(db.execute('SELECT * FROM promotion_events WHERE memory_id=?', (approved['memory_id'],)).fetchone())
        self.assertEqual(json.loads(event['actor']), ['principal', 'owner', 'deploy', 'w'])
        self.assertEqual((event['source_turn_id'], event['scope']), (receipt['source_turn_id'], 'workspace'))
        self.assertEqual(self.memory_row(approved['memory_id'])['provenance_ref'], 'turn:' + event['source_turn_id'])
        # Forget tombstones the bound memory without touching the immutable evidence trail.
        self.service.dispatch('forget', {'id': approved['memory_id']}, principal=self.owner)
        self.assertEqual(self.recall('Quillbark synthetic tea')['results'], [])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT count(*) FROM source_turn_receipts').fetchone()[0], 1)

    def test_approval_binding_audit_and_replay_roll_back_together(self):
        self.service.security.provision('owner', 'deploy', 'w', 'read-write', token='synthetic-atomic-token')
        owner = self.service.security.authenticate('synthetic-atomic-token')
        receipt = self.capture(principal=owner)
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER synthetic_failure BEFORE INSERT ON audit_events WHEN NEW.operation='candidate_approve' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.approve(receipt['candidate_id'], principal=owner, request_id='failed-key')
        self.assertEqual(self.store.candidate_inspect(receipt['candidate_id'])['status'], 'pending')
        self.assertEqual(self.store.list_facts(), [])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM promotion_events').fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM requests WHERE request_id='failed-key'").fetchone()[0], 0)
        self.assertEqual(self.recall('Quillbark synthetic tea', principal=owner)['results'], [])

    def test_direct_store_capture_without_principal_binds_only_receipted_evidence(self):
        receipt = self.store.ingest_turn('c', 's', 'direct', 'remember that Quillbark direct synthetic claim', actor='operator')
        approved = self.store.candidate_approve(receipt['candidate_id'])
        row = self.memory_row(approved['memory_id'])
        self.assertEqual((row['provenance_status'], row['provenance_ref'], row['provenance_hash'], row['provenance_version']),
                         ('verified', 'turn:' + receipt['source_turn_id'], receipt['candidate']['content_hash'], receipt['receipt_version']))
        self.assertEqual([r['id'] for r in self.store.search('Quillbark direct synthetic')], [approved['memory_id']])
        manual = self.store.candidate_enqueue('Quillbark manual direct synthetic proposal', 'manual')
        promoted = self.store.candidate_approve(manual['id'])
        self.assertEqual(self.memory_row(promoted['memory_id'])['provenance_status'], 'legacy')

    def test_approval_binding_creates_no_vector_cleanup_obligation_for_unmaterialized_memory(self):
        """Regression (sibling of the Store.correct release-160 fix): binding the
        promoted claim to its turn receipt by UPDATE after _insert fired
        vector_source_update, which enqueued an unknown-target forget_cleanup_jobs
        row for a memory that was never written to any vector backend. Unknown
        targets are sticky and unacknowledgeable, so forget_cleanup_process stayed
        retry_pending for the workspace after every approved capture. The
        promoted memory must be bound in its INSERT and owe nothing."""
        receipt = self.capture()
        approved = self.approve(receipt['candidate_id'])
        row = self.memory_row(approved['memory_id'])
        self.assertEqual((row['provenance_status'], row['provenance_ref'], row['provenance_hash'], row['provenance_version']),
                         ('verified', 'turn:' + receipt['source_turn_id'], receipt['candidate']['content_hash'], receipt['receipt_version']))
        classification = self.service.dispatch('provenance_inspect', {'id': approved['memory_id']}, principal=self.owner)
        self.assertEqual((classification['classification'], classification['eligible']), ('verified', True))
        self.assertFalse(self.service.dispatch('provenance_repair', {'id': approved['memory_id'], 'user_confirmed': True},
                                               principal=self.owner)['repair_applied'])
        with self.store._connection() as db:
            jobs = [dict(r) for r in db.execute('SELECT fact_id,status,unknown_target FROM forget_cleanup_jobs')]
        self.assertEqual(jobs, [], jobs)
        self.assertEqual(self.store.forget_cleanup_jobs(), [])
        self.assertEqual(self.store.forget_cleanup_jobs(status='complete'), [])
        # Real mutations of the now-persisted row still owe cleanup: the fence is
        # about never-materialized rows, not about suppressing invalidations.
        with self.store.transaction() as db:
            db.execute("UPDATE memories SET content=content||' (edited)' WHERE id=?", (approved['memory_id'],))
        self.assertEqual([j['fact_id'] for j in self.store.forget_cleanup_jobs()], [approved['memory_id']])

    def test_direct_store_approval_binding_owes_no_cleanup_and_unlinked_stays_legacy_without_jobs(self):
        receipt = self.store.ingest_turn('c', 's', 'direct', 'remember that Quillbark direct synthetic claim', actor='operator')
        approved = self.store.candidate_approve(receipt['candidate_id'])
        self.assertEqual(self.memory_row(approved['memory_id'])['provenance_status'], 'verified')
        manual = self.store.candidate_enqueue('Quillbark manual direct synthetic proposal', 'manual')
        promoted = self.store.candidate_approve(manual['id'])
        self.assertEqual(self.memory_row(promoted['memory_id'])['provenance_status'], 'legacy')
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM forget_cleanup_jobs').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
