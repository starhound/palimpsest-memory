"""Session handoff boundaries: atomicity, replay, scope and actor binding.

These are the gaps a review of the native handoff found: the direct-Store
import loop was not one transaction, repeats duplicated items, a session
identifier owned by another scope could be reopened, and the pins query was
keyed by session id alone.  Each case below failed before the fix.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.session_handoff import session_export, session_import
from palimpsest.store import Store


class SessionHandoffBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'handoff.sqlite3'
        self.alpha = Store(self.path, namespace='ns', workspace='alpha')
        self.beta = Store(self.path, namespace='ns', workspace='beta')
        self.alpha.session_put('work-1', 'Resume Atlas certificate rotation at 15%', source='turn-1')
        self.alpha.session_put('work-1', 'Release notes stay in YAML', source='turn-2')
        self.alpha.session_pin('work-1', 'Target region is east-new')
        self.document = session_export(self.alpha, 'work-1')['document']

    def tearDown(self):
        self.td.cleanup()

    def session_rows(self, store, session_id):
        with store._connection() as db:
            session = db.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
            pins = [r[0] for r in db.execute('SELECT content FROM session_pins WHERE session_id=?', (session_id,))]
            ledger = db.execute("SELECT COUNT(*) FROM requests WHERE operation='session_import'").fetchone()[0]
        return (dict(session) if session else None), pins, ledger

    def durable(self, store):
        return [row for row in store.list_facts() if row.get('memory_type') != 'working']

    def test_direct_store_import_rolls_back_completely_on_late_failure(self):
        with patch.object(self.alpha, 'session_pin', side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):
                session_import(self.alpha, self.document, session_id='work-2')
        session, pins, ledger = self.session_rows(self.alpha, 'work-2')
        self.assertIsNone(session, 'a failed import must not leave the session open')
        self.assertEqual((pins, ledger), ([], 0))
        self.assertEqual(self.alpha.session_get('work-2'), [])
        # The store is still usable and a clean retry succeeds in full.
        imported = session_import(self.alpha, self.document, session_id='work-2')
        self.assertEqual(imported['items_imported'], 3)
        self.assertEqual(len(self.alpha.session_get('work-2')), 3)

    def test_exact_repeat_is_a_replay_and_changed_payload_conflicts(self):
        first = session_import(self.alpha, self.document, session_id='work-2', request_id='imp-1')
        second = session_import(self.alpha, self.document, session_id='work-2', request_id='imp-1')
        self.assertEqual((first['replayed'], second['replayed']), (False, True))
        self.assertEqual(second['document_sha256'], first['document_sha256'])
        self.assertEqual(len(self.alpha.session_get('work-2')), 3, 'replay must not duplicate items')
        # Without a request_id the same document into the same session is still a no-op.
        third = session_import(self.alpha, self.document, session_id='work-2')
        self.assertTrue(third['replayed'])
        self.assertEqual(len(self.alpha.session_get('work-2')), 3)
        # Same key, different payload: conflict, nothing written.
        self.alpha.session_put('work-1', 'A fourth item', source='turn-4')
        changed = session_export(self.alpha, 'work-1')['document']
        self.assertNotEqual(changed['sha256'], self.document['sha256'])
        with self.assertRaises(IdempotencyConflict):
            session_import(self.alpha, changed, session_id='work-2', request_id='imp-1')
        with self.assertRaises(IdempotencyConflict):
            session_import(self.alpha, self.document, session_id='work-3', request_id='imp-1')
        self.assertEqual(len(self.alpha.session_get('work-2')), 3)
        self.assertIsNone(self.session_rows(self.alpha, 'work-3')[0])
        # A genuinely different document may still be appended explicitly.
        appended = session_import(self.alpha, changed, session_id='work-2')
        self.assertFalse(appended['replayed'])
        self.assertEqual(len(self.alpha.session_get('work-2', limit=20)), 7)
        self.assertEqual(self.durable(self.alpha), [])

    def test_import_never_reopens_or_pins_into_a_session_owned_by_another_scope(self):
        snapshot = self.session_rows(self.alpha, 'work-1')
        with self.assertRaises(PermissionError):
            session_import(self.beta, self.document, allow_foreign_scope=True)  # target defaults to 'work-1'
        with self.assertRaises(PermissionError):
            session_import(self.beta, self.document, session_id='work-1', allow_foreign_scope=True)
        self.assertEqual(self.session_rows(self.alpha, 'work-1'), snapshot)
        with self.assertRaises(KeyError):
            session_export(self.beta, 'work-1')
        self.assertEqual(self.beta.session_get('work-1'), [])
        # Beta may import the foreign document under its own session identifier only.
        imported = session_import(self.beta, self.document, session_id='beta-1', allow_foreign_scope=True)
        self.assertEqual(imported['items_imported'], 3)
        self.assertEqual(self.session_rows(self.beta, 'beta-1')[0]['workspace'], 'beta')
        self.assertEqual(session_export(self.alpha, 'work-1')['document']['items'], self.document['items'])

    def test_allow_foreign_scope_never_changes_target_scope_or_elevates_the_caller(self):
        beta_principal = Identity('beta-agent', 'deploy', 'beta')
        alpha_principal = Identity('alpha-agent', 'deploy', 'alpha')
        service = Service(self.beta)
        with self.assertRaises(PermissionError):
            service.dispatch('session_import', {'document': self.document, 'allow_foreign_scope': True, 'session_id': 'x-1'}, principal=alpha_principal)
        with self.assertRaises(PermissionError):
            service.dispatch('session_import', {'document': self.document, 'allow_foreign_scope': True, 'import_as_candidates': True}, principal=alpha_principal)
        self.assertEqual(self.beta.candidate_list(), [])
        result = service.dispatch('session_import', {'document': self.document, 'allow_foreign_scope': True, 'import_as_candidates': True}, principal=beta_principal)
        self.assertEqual((result['mode'], result['candidates_enqueued']), ('candidates', 3))
        rows = self.beta.candidate_list()
        self.assertTrue(all((r['namespace'], r['workspace'], r['agent'], r['deployment']) == ('ns', 'beta', 'beta-agent', 'deploy') for r in rows))
        self.assertEqual(self.alpha.candidate_list(), [])
        self.assertEqual(result['integrity'], 'sha256-document-hash; not authentication')

    def test_untrusted_handoff_candidates_need_explicit_actor_bound_approval(self):
        importer = Identity('importer', 'deploy', 'beta')
        bystander = Identity('bystander', 'deploy', 'beta')
        service = Service(self.beta)
        result = service.dispatch('session_import', {'document': self.document, 'allow_foreign_scope': True, 'import_as_candidates': True}, principal=importer)
        self.assertEqual(self.durable(self.beta), [])
        target = result['candidate_ids'][0]
        self.assertEqual(service.dispatch('candidate_list', {}, principal=bystander)['results'], [])
        with self.assertRaises(PermissionError):
            service.dispatch('candidate_approve', {'id': target}, principal=bystander)
        with self.assertRaises(PermissionError):
            service.dispatch('candidate_review_approve', {'id': target, 'confirmed_content_sha256': '0' * 64}, principal=importer)
        self.assertEqual(self.durable(self.beta), [])
        # Replaying the import creates no second batch.
        again = service.dispatch('session_import', {'document': self.document, 'allow_foreign_scope': True, 'import_as_candidates': True}, principal=importer)
        self.assertEqual(sorted(again['candidate_ids']), sorted(result['candidate_ids']))
        self.assertEqual(len(self.beta.candidate_list()), 3)
        approved = service.dispatch('candidate_approve', {'id': target}, principal=importer)
        self.assertEqual((approved['status'], approved['visibility']), ('approved', 'workspace'))
        self.assertEqual(len(self.durable(self.beta)), 1)
        self.assertEqual(json.loads(self.beta.candidate_inspect(target)['provenance'])['document_sha256'], self.document['sha256'])


if __name__ == '__main__':
    unittest.main()
