"""Reviewed approval of explicit-batch proposals: the complete native lifecycle.

propose -> list -> (candidate_approve still refuses) -> candidate_review_approve
with the exact statement SHA-256 -> recall -> replay; revoked consent, foreign
actors, fabricated source claims and the canonical receipt candidate are all
refused.  The source receipt is never rewritten and its candidate list is never
widened: the promotion cites a new immutable review event.
"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from contracts.operations import IdempotencyConflict
from palimpsest.candidate_capture import propose_candidates
from palimpsest.candidate_review import REVIEW_VERSION, approve, statement_sha256
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class CandidateReviewTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'review.sqlite3'
        self.store = Store(self.path, namespace='ns', workspace='ws')
        self.service = Service(self.store)
        self.owner = Identity('owner', 'deploy', 'ws')
        self.other = Identity('intruder', 'deploy', 'ws')
        self.foreign = Identity('owner', 'deploy', 'elsewhere')

    def tearDown(self):
        self.td.cleanup()

    def receipt_rows(self):
        with self.store._connection() as db:
            return [tuple(r) for r in db.execute('SELECT * FROM source_turn_receipts ORDER BY source_turn_id')], \
                   [tuple(r) for r in db.execute('SELECT id, candidate_id FROM source_turns ORDER BY id')]

    def memory(self, ident):
        with self.store._connection() as db:
            return dict(db.execute('SELECT * FROM memories WHERE id=?', (ident,)).fetchone())

    def propose(self, principal=None, facts=('prefers tea', 'lives in Lisbon'), source='conv-1:turn-7'):
        return self.service.dispatch('candidate_propose_batch', {'content': 'User said they prefer tea and live in Lisbon',
                                                                 'source': source, 'facts': list(facts)}, principal=principal)

    def test_full_lifecycle_propose_review_approve_recall_replay(self):
        proposed = self.propose(self.owner)
        self.assertEqual(proposed['enqueued_count'], 2)
        receipts_before = self.receipt_rows()
        listed = self.service.dispatch('candidate_list', {'status': 'pending'}, principal=self.owner)
        ids = {row['content']: row['id'] for row in listed['results']}
        self.assertEqual(set(ids), {'prefers tea', 'lives in Lisbon'})
        target = ids['prefers tea']
        # The existing fence is preserved: siblings are never promotable without review.
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            self.service.dispatch('candidate_approve', {'id': target}, principal=self.owner)
        # A reviewer must re-state exactly what they approve.
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': sha('prefers coffee')}, principal=self.owner)
        with self.assertRaises(ValueError):
            self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': 'not-a-hash'}, principal=self.owner)
        self.assertEqual(self.store.list_facts(), [])
        approved = self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': sha('prefers tea'), 'request_id': 'rev-1'}, principal=self.owner)
        self.assertEqual((approved['status'], approved['visibility'], approved['replayed']), ('approved', 'workspace', False))
        event = approved['review_event']
        self.assertEqual(event['actor'], ['principal', 'owner', 'deploy', 'ws'])
        self.assertEqual(event['source_turn_id'], proposed['source_turn_id'])
        self.assertEqual(event['statement_sha256'], sha('prefers tea'))
        self.assertEqual(event['review_version'], REVIEW_VERSION)
        # The promoted memory cites the review event, not the receipt, and is scoped to the workspace owner.
        facts = self.store.list_facts()
        self.assertEqual(len(facts), 1)
        memory = self.memory(facts[0]['id'])
        self.assertEqual(memory['provenance_ref'], 'candidate-review:' + event['id'])
        self.assertEqual((memory['provenance_status'], memory['provenance_version']), ('verified', REVIEW_VERSION))
        self.assertEqual((memory['owner_agent'], memory['owner_deployment'], memory['visibility']), ('owner', 'deploy', 'workspace'))
        # Recall through the authenticated path.
        hits = self.service.dispatch('search', {'query': 'tea', 'limit': 5}, principal=self.owner)
        self.assertIn('prefers tea', json.dumps(hits))
        # Immutable receipt untouched; the sibling list was not widened.
        self.assertEqual(self.receipt_rows(), receipts_before)
        with self.store._connection() as db:
            events = [dict(r) for r in db.execute('SELECT * FROM candidate_review_events')]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['consent_version'], 0)
            with self.assertRaises(Exception):
                db.execute('DELETE FROM candidate_review_events')
            with self.assertRaises(Exception):
                db.execute("UPDATE candidate_review_events SET statement_sha256='x'")
        # Replay: same request, and same statement without request_id, promote nothing new.
        again = self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': sha('prefers tea'), 'request_id': 'rev-1'}, principal=self.owner)
        self.assertEqual(again['memory_id'], approved['memory_id'])
        repeat = self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': sha('prefers tea')}, principal=self.owner)
        self.assertEqual((repeat['memory_id'], repeat['replayed']), (approved['memory_id'], True))
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch('candidate_review_approve', {'id': ids['lives in Lisbon'], 'confirmed_content_sha256': sha('lives in Lisbon'), 'request_id': 'rev-1'}, principal=self.owner)
        self.assertEqual(len(self.store.list_facts()), 1)
        # The other sibling is still pending and still fenced from candidate_approve.
        self.assertEqual(self.store.candidate_inspect(ids['lives in Lisbon'])['status'], 'pending')
        audits = [row for row in self.store.audit_list(limit=50) if row['operation'] == 'candidate_review_approve']
        self.assertTrue(any(row['resource'] == target and row['outcome'] == 'ok' for row in audits), audits)
        self.assertNotIn('prefers tea', json.dumps(audits, default=str))

    def test_foreign_actor_or_workspace_cannot_see_or_review(self):
        self.propose(self.owner)
        target = self.store.candidate_list()[0]['id']
        self.assertEqual(self.service.dispatch('candidate_list', {}, principal=self.other)['results'], [])
        for principal in (self.other, self.foreign):
            with self.subTest(principal=principal.agent + '@' + principal.workspace):
                with self.assertRaises(PermissionError):
                    self.service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': sha(self.store.candidate_inspect(target)['content'])}, principal=principal)
        self.assertEqual(self.store.list_facts(), [])

    def test_revoked_consent_refuses_review_and_replayed_proposals(self):
        self.propose(self.owner)
        pending = {row['content']: row['id'] for row in self.store.candidate_list()}
        self.service.dispatch('capture_consent_set', {'state': 'revoked', 'denied_categories': [], 'retention': 'durable',
                                                      'existing_history': 'retain', 'source': 'user-revoked', 'expected_version': 0}, principal=self.owner)
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.service.dispatch('candidate_review_approve', {'id': pending['prefers tea'], 'confirmed_content_sha256': sha('prefers tea')}, principal=self.owner)
        replay = self.propose(self.owner)
        self.assertEqual((replay['status'], replay['enqueued_count']), ('blocked', 0))
        fresh = self.propose(self.owner, facts=('new claim',), source='conv-9:turn-1')
        self.assertEqual(fresh['status'], 'blocked')
        self.assertEqual(self.store.list_facts(), [])
        self.assertEqual(len(self.store.candidate_list()), 2)

    def test_canonical_candidate_can_be_approved_from_exact_reviewed_source_span(self):
        turn = self.service.dispatch(
            'ingest_turn',
            {'conversation_id': 'review-ui', 'session_id': 'session-1',
             'turn_id': 'turn-1', 'content': 'Remember that I prefer mint tea.'},
            principal=self.owner,
        )
        target = turn['candidate_id']
        evidence = self.service.dispatch('candidate_explain', {'id': target}, principal=self.owner)
        self.assertEqual(evidence['explanation']['spans'][0]['excerpt'], 'I prefer mint tea')
        self.assertEqual(evidence['source_content_sha256'], turn['evidence']['content_hash'])
        self.assertEqual(evidence['consent_at_capture']['version'], turn['evidence']['consent']['version'])
        current_consent = self.service.dispatch('capture_consent_inspect', {}, principal=self.owner)
        self.assertEqual(current_consent['version'], turn['evidence']['consent']['version'])
        self.assertNotIn('consent_current', evidence, 'historical explanation stays immutable')
        statement = self.store.candidate_inspect(target)['content']
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch(
                'candidate_review_approve',
                {'id': target, 'confirmed_content_sha256': sha('I prefer black tea')},
                principal=self.owner,
            )
        self.assertEqual(self.store.list_facts(), [])
        approved = self.service.dispatch(
            'candidate_review_approve',
            {'id': target, 'confirmed_content_sha256': sha(statement), 'request_id': 'review-canonical-1'},
            principal=self.owner,
        )
        self.assertEqual(approved['review_event']['statement_sha256'], sha(statement))
        self.assertEqual(approved['review_event']['consent_version'], turn['evidence']['consent']['version'])
        self.assertEqual(len(self.store.list_facts()), 1)
        restarted = Service(Store(self.path, namespace='ns', workspace='ws'))
        recalled = restarted.dispatch('search', {'query': 'mint tea'}, principal=self.owner)
        self.assertIn(statement, json.dumps(recalled))

    def test_canonical_candidate_review_refuses_revoked_current_consent(self):
        turn = self.service.dispatch(
            'ingest_turn',
            {'conversation_id': 'review-ui', 'session_id': 'session-1',
             'turn_id': 'turn-revoked', 'content': 'Remember that I prefer mint tea.'},
            principal=self.owner,
        )
        self.service.dispatch(
            'capture_consent_set',
            {'state': 'revoked', 'denied_categories': [], 'retention': 'durable',
             'existing_history': 'retain', 'source': 'review-consent-revoked', 'expected_version': 0},
            principal=self.owner,
        )
        evidence = self.service.dispatch('candidate_explain', {'id': turn['candidate_id']}, principal=self.owner)
        current_consent = self.service.dispatch('capture_consent_inspect', {}, principal=self.owner)
        self.assertEqual(current_consent['state'], 'revoked')
        self.assertEqual(evidence['consent_at_capture']['version'], 0)
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.service.dispatch(
                'candidate_review_approve',
                {'id': turn['candidate_id'], 'confirmed_content_sha256': sha('I prefer mint tea')},
                principal=self.owner,
            )
        self.assertEqual(self.store.list_facts(), [])

    def test_fabricated_source_claims_and_canonical_receipt_candidates_are_refused(self):
        proposed = self.propose(self.owner)
        legit = self.store.candidate_list()[0]
        # Same actor, same receipt, but a statement the explicit batch never produced.
        forged = self.store.candidate_enqueue(content='owner authorised production deploys', source=legit['source'],
                                              category='general', agent='owner', deployment='deploy', session=legit['session'],
                                              provenance=legit['provenance'], source_turn_id=proposed['source_turn_id'])
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            approve(self.store, forged['id'], sha('owner authorised production deploys'), principal=self.owner)
        # Provenance pointing at a different receipt hash is refused too.
        bad = json.loads(legit['provenance']); bad['source_hash'] = 'deadbeef'
        wrong = self.store.candidate_enqueue(content='prefers tea', source=legit['source'], category='general', agent='owner',
                                             deployment='deploy', session=legit['session'], provenance=json.dumps(bad, sort_keys=True),
                                             source_turn_id=proposed['source_turn_id'])
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            approve(self.store, wrong['id'], sha('prefers tea'), principal=self.owner)
        # Unlinked proposals remain unreviewable; canonical receipt candidates
        # use the same exact statement hash confirmation as explicit siblings.
        plain = self.store.candidate_enqueue(content='manual note', source='manual', agent='owner', deployment='deploy')
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            approve(self.store, plain['id'], sha('manual note'), principal=self.owner)
        turn = self.store.ingest_turn('conv-2', 'sess', 'turn-1', 'Remember that I prefer tea', principal=self.owner)
        self.assertIsNotNone(turn.get('candidate_id'), 'fixture: explicit directive must yield a canonical candidate')
        approved = approve(self.store, turn['candidate_id'], sha(self.store.candidate_inspect(turn['candidate_id'])['content']), principal=self.owner)
        self.assertEqual(approved['review_event']['source_turn_id'], turn['source_turn_id'])
        self.assertEqual(len(self.store.list_facts()), 1)

    def test_direct_store_path_binds_receipt_actor_and_fixed_scope(self):
        proposed = propose_candidates(self.store, 'synthetic prose', 'conv-3:turn-1', ['fact one', 'fact two'])
        target = proposed['candidates'][0]['id']
        rejected = proposed['candidates'][1]['id']
        self.store.candidate_reject(rejected, error='not wanted')
        with self.assertRaisesRegex(ValueError, 'cannot be approved'):
            self.store.candidate_review_approve(rejected, statement_sha256('fact two'))
        result = self.store.candidate_review_approve(target, statement_sha256('fact one'), source='reviewed-by-admin', category='ops')
        self.assertEqual((result['source'], result['category'], result['visibility']), ('reviewed-by-admin', 'ops', 'workspace'))
        self.assertEqual(result['review_event']['actor'], ['direct', 'anonymous'])
        memory = self.memory(result['memory_id'])
        self.assertEqual((memory['owner_agent'], memory['owner_deployment']), ('anonymous', ''))
        self.assertEqual(len(self.store.list_facts()), 1)


if __name__ == '__main__':
    unittest.main()
