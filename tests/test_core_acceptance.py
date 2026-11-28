"""Original issue acceptance regressions, using disposable local state only."""
import json
import tempfile
import unittest
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CoreAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'memory.db', namespace='n', workspace='w')
        self.owner = Identity('owner', 'deploy', 'w')
        self.service = Service(self.store, require_principal=True)

    def capture(self, turn='t'):
        return self.service.dispatch('ingest_turn', dict(conversation_id='c', session_id='s',
            turn_id=turn, content='remember that I prefer synthetic tea'), principal=self.owner)

    def revoke(self):
        self.store.capture_consent_set('revoked', [], 'durable', 'retain', 'user:settings', 0,
                                       principal=self.owner)

    def dump(self):
        with self.store._connection() as db:
            return '\n'.join(db.iterdump())

    def test_detached_or_repointed_candidate_cannot_escape_source_consent(self):
        receipt = self.capture()
        other = self.service.dispatch('ingest_turn', dict(conversation_id='other', session_id='s',
            turn_id='t', content='synthetic sky is blue'),
            principal=Identity('other', 'deploy', 'w'))
        self.revoke()
        for source_id in (None, other['source_turn_id']):
            with self.subTest(source_id=source_id):
                with self.store.transaction() as db:
                    db.execute("UPDATE semantic_candidates SET source_turn_id=?,agent=NULL,deployment=NULL,status='failed' WHERE id=?",
                               (source_id, receipt['candidate_id']))
                before = self.dump()
                with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
                    self.store.candidate_retry(receipt['candidate_id'])
                self.assertEqual(before, self.dump())
                with self.store.transaction() as db:
                    db.execute("UPDATE semantic_candidates SET status='pending' WHERE id=?", (receipt['candidate_id'],))
                before = self.dump()
                self.assertNotIn(receipt['candidate_id'], [r['id'] for r in self.store.candidate_worker_run()])
                self.assertEqual(before, self.dump())

    def test_cached_retry_rechecks_detached_source_binding(self):
        receipt = self.capture()
        self.store.candidate_fail(receipt['candidate_id'], 'synthetic failure')
        self.store.candidate_retry(receipt['candidate_id'], request_id='retry')
        self.revoke()
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET source_turn_id=NULL,agent=NULL,deployment=NULL WHERE id=?',
                       (receipt['candidate_id'],))
        before = self.dump()
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            self.store.candidate_retry(receipt['candidate_id'], request_id='retry')
        self.assertEqual(before, self.dump())

    def test_lifecycle_checks_promotion_source_reciprocity_without_exposing_evidence(self):
        first, second = self.capture(), self.capture('second')
        approved = self.service.dispatch('candidate_approve', {'id': first['candidate_id']}, principal=self.owner)
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET source_turn_id=? WHERE id=?',
                       (second['source_turn_id'], first['candidate_id']))
        before = self.dump()
        result = self.store.lifecycle_integrity(principal=self.owner)
        self.assertEqual(result['counts']['broken_event_link'], 1)
        finding = next(f for f in result['findings'] if f['reason_code'] == 'broken_event_link')
        self.assertEqual(finding, dict(reason_code='broken_event_link', memory_id=approved['memory_id'],
                                      repair=dict(status='nonrepairable', operation=None)))
        self.assertNotIn(first['source_turn_id'], json.dumps(result))
        self.assertEqual(before, self.dump())

    def test_future_vector_expiry_obligation_is_not_a_stale_reference(self):
        fact = self.store.remember('synthetic cedar', 'test')
        with self.store.transaction() as db:
            db.execute('INSERT INTO retention VALUES(?,?,?)', (fact['id'], '2999-01-01T00:00:00Z', 'suppress'))
            db.execute("UPDATE forget_cleanup_jobs SET not_before='2999-01-01T00:00:00Z' WHERE fact_id=?", (fact['id'],))
        before = self.dump()
        self.assertEqual(self.store.lifecycle_integrity()['counts']['stale_vector_reference'], 0)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT status FROM forget_cleanup_jobs WHERE fact_id=?', (fact['id'],)).fetchone()[0], 'pending')
        self.assertEqual(before, self.dump())

    def test_expired_active_local_vector_is_reported_even_after_cleanup_completion(self):
        fact = self.store.remember('synthetic cedar', 'test')
        with self.store.transaction() as db:
            db.execute('INSERT INTO retention VALUES(?,?,?)', (fact['id'], '2000-01-01T00:00:00Z', 'suppress'))
            db.execute("UPDATE forget_cleanup_jobs SET status='complete' WHERE fact_id=?", (fact['id'],))
            db.execute('INSERT INTO embeddings VALUES(?,?,?)', (fact['id'], '[1,0]', 'fixture'))
        before = self.dump()
        result = self.store.lifecycle_integrity()
        self.assertEqual(result['counts']['stale_vector_reference'], 1)
        finding = next(f for f in result['findings'] if f['reason_code'] == 'stale_vector_reference')
        self.assertEqual(finding['repair'], dict(status='nonrepairable', operation=None))
        self.assertEqual(before, self.dump())


    def test_explicit_batch_siblings_remain_proposals_not_receipt_bound_promotions(self):
        # Native replacement for the retired Mem0 extractor: explicitly stated
        # facts bound to a source-turn receipt stay proposals, never promotions.
        from palimpsest.candidate_capture import propose_candidates
        result = propose_candidates(self.store, 'synthetic prose', 'capture:legacy', ['synthetic tea preference'], principal=self.owner)
        self.assertEqual(result['enqueued_count'], 1)
        self.assertEqual(result['model_used'], 'none')
        self.assertEqual(result['durable_facts_created'], 0)
        candidate = result['candidates'][0]
        before = self.dump()
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            self.store.candidate_approve(candidate['id'], principal=self.owner)
        self.assertEqual(before, self.dump())
        self.assertEqual(self.store.list_facts(), [])
        self.revoke()
        self.assertEqual(self.store.candidate_worker_run(), [])

    def test_unlinked_import_proposals_use_authenticated_workspace_on_approval(self):
        candidate = self.store.candidate_enqueue('synthetic imported proposal', 'openmemory:fixture',
                                                 agent='owner', deployment='deploy')
        self.assertIsNone(candidate['proposed_scope'])
        approved = self.service.dispatch('candidate_approve', {'id': candidate['id']}, principal=self.owner)
        self.assertEqual(approved['visibility'], 'workspace')
        fact = self.store.inspect(approved['memory_id'])
        self.assertEqual((fact['owner_agent'], fact['owner_deployment']), ('owner', 'deploy'))
        pending = self.store.candidate_enqueue('another synthetic import', 'openmemory:fixture',
                                              agent='owner', deployment='deploy')
        self.revoke()
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.store.candidate_approve(pending['id'], principal=self.owner)
        self.assertEqual(self.store.candidate_worker_run(), [])


if __name__ == '__main__':
    unittest.main()
