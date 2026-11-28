"""Issue 14: disposable synthetic capture, never production state."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store

# The assigned-base receipt gate replays the historical source_turns module.
# That object lives in upstream ancestry absent from a public source-only
# snapshot, so report the absence explicitly rather than erroring in git.
ASSIGNED_BASE_COMMIT = 'dec042654e114681d2a84ca0a7cdd7e7c04f183d'


def assigned_base_source():
    """Return the historical source_turns.py text, or None when unavailable."""
    import subprocess
    root = Path(__file__).resolve().parents[1]
    try:
        return subprocess.check_output(
            ['git', '-C', str(root), 'show',
             ASSIGNED_BASE_COMMIT + ':palimpsest/source_turns.py'],
            text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None


class CaptureConsentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.svc = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.args = dict(conversation_id='c', session_id='s', turn_id='t', content='remember that I prefer synthetic tea')

    def call(self, op, args=None, principal=None):
        return self.svc.dispatch(op, args or {}, principal=principal or self.owner)

    def policy(self, **changes):
        args = dict(state='active', denied_categories=[], retention='durable', existing_history='retain', source='user:settings', expected_version=self.call('capture_consent_inspect')['version'])
        args.update(changes)
        return self.call('capture_consent_set', args)

    def test_default_inspectable_and_no_silent_opt_in(self):
        result = self.call('capture_consent_inspect')
        self.assertEqual(result['version'], 0)
        self.assertEqual(result['source'], 'legacy-explicit-capture-v1')
        self.assertFalse(result['explicit'])
        self.assertEqual(self.call('ingest_turn', self.args)['status'], 'candidate')
        self.assertEqual(self.store.list_facts(), [])

    def test_pause_revocation_and_no_capture_retention_precede_extraction_and_storage(self):
        for change, reason in [(dict(state='paused'), 'capture_paused'), (dict(state='revoked'), 'consent_revoked'), (dict(retention='no_capture'), 'retention_no_capture')]:
            self.policy(**change)
            with patch('palimpsest.source_turns.extract_explicit') as extract:
                result = self.call('ingest_turn', self.args)
            self.assertEqual(result['reason'], reason)
            self.assertEqual(result['status'], 'blocked')
            extract.assert_not_called()
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 0)
            self.assertNotIn('synthetic tea', '\n'.join(db.iterdump()))

    def test_category_denial_before_extraction_and_no_spoofed_override(self):
        self.policy(denied_categories=['preference'])
        with patch('palimpsest.source_turns.extract_explicit') as extract:
            self.assertEqual(self.call('ingest_turn', self.args)['reason'], 'category_denied')
        extract.assert_not_called()
        allowed = self.call('ingest_turn', dict(self.args, content='remember that synthetic sky is blue'))
        self.assertEqual(allowed['status'], 'candidate')
        with self.assertRaises(ValueError):
            self.call('ingest_turn', dict(self.args, category='general'))

    def test_version_source_restart_scope_and_immutable_events(self):
        first = self.policy(state='paused')
        self.assertEqual(first['version'], 1)
        self.assertTrue(first['explicit'])
        self.assertEqual(first['source'], 'user:settings')
        restarted = Service(Store(self.path, namespace='n', workspace='w'), require_principal=True)
        self.assertEqual(restarted.dispatch('capture_consent_inspect', {}, principal=self.owner), first)
        self.assertEqual(self.call('capture_consent_inspect', principal=self.other)['version'], 0)
        with self.assertRaises(IdempotencyConflict):
            self.policy(expected_version=0)
        for sql in ['DELETE FROM capture_consent_events', 'UPDATE capture_consent_events SET version=2', 'INSERT OR REPLACE INTO capture_consent_events SELECT * FROM capture_consent_events']:
            with self.assertRaises(sqlite3.IntegrityError), self.store.transaction() as db:
                db.execute(sql)

    def test_receipt_replay_is_not_permission_for_new_mutation(self):
        first = self.call('ingest_turn', self.args)
        self.policy(state='revoked')
        self.assertEqual(self.call('ingest_turn', self.args), first)
        self.assertEqual(self.call('ingest_turn', dict(self.args, turn_id='new'))['reason'], 'consent_revoked')
        for op, args in [('candidate_approve', {'id': first['candidate_id']}), ('candidate_retry', {'id': first['candidate_id']}), ('candidate_enqueue', dict(content='synthetic forged', source='test', source_turn_id=first['source_turn_id']))]:
            with self.subTest(op=op), self.assertRaisesRegex(PermissionError, 'consent_revoked'):
                self.call(op, args)
        self.assertEqual(self.call('candidate_worker_run'), [])
        self.assertIsNone(self.store.candidate_inspect(first['candidate_id'])['embedding'])
        self.assertEqual(self.store.list_facts(), [])

    def test_cached_approval_and_direct_store_cannot_bypass_revocation(self):
        first = self.call('ingest_turn', self.args)
        args = dict(id=first['candidate_id'], request_id='approve')
        self.call('candidate_approve', args)
        self.policy(state='revoked')
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.call('candidate_approve', args)
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.store.candidate_approve(first['candidate_id'])
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.store.candidate_enqueue('synthetic forged', 'test', source_turn_id=first['source_turn_id'])

    def test_retention_choices_preserve_existing_history_and_require_separate_erasure(self):
        first = self.call('ingest_turn', self.args)
        approved = self.call('candidate_approve', {'id': first['candidate_id']})
        before = self.store.source_turn_inspect(first['source_turn_id'])
        result = self.policy(state='revoked', existing_history='separate_erasure')
        self.assertEqual(result['history_action'], 'none_separate_authorization_required')
        self.assertEqual(self.store.source_turn_inspect(first['source_turn_id']), before)
        self.assertEqual(self.store.candidate_inspect(first['candidate_id'])['memory_id'], approved['memory_id'])
        self.assertEqual(len(self.store.list_facts()), 1)
        with self.assertRaises(ValueError):
            self.policy(existing_history='erase')

    def test_explicit_batch_blocked_before_any_receipt_write_even_on_original_receipt(self):
        # Native replacement for the retired Mem0 extractor: the caller states the
        # facts explicitly; consent is still checked before any persistence.
        from palimpsest.candidate_capture import propose_candidates
        propose_candidates(self.store, 'synthetic prose', 'capture:old', ['synthetic extracted'], principal=self.owner)
        self.policy(state='revoked')
        with patch.object(self.store, 'ingest_turn', wraps=self.store.ingest_turn) as ingest:
            for source in ['capture:new', 'capture:old']:
                result = propose_candidates(self.store, 'synthetic prose', source, ['synthetic extracted'], principal=self.owner)
                self.assertEqual(result['blocker_reason'], 'consent_revoked')
                self.assertEqual(result['enqueued_count'], 0)
        ingest.assert_not_called()

    def test_explicit_batch_denied_category_cannot_be_relabelled(self):
        from palimpsest.candidate_capture import propose_candidates
        self.policy(denied_categories=['preference'])
        result = propose_candidates(self.store, 'synthetic prose', 'capture:new', ['synthetic preference'], category='preference', principal=self.owner)
        self.assertEqual(result['blocker_reason'], 'category_denied')
        self.assertEqual(self.store.candidate_list(), [])
        # A preference-bearing source turn captured under a 'general' label is
        # fenced by the receipt's preflight category before anything is enqueued.
        proposed = propose_candidates(self.store, 'I prefer synthetic tea', 'capture:relabel', ['synthetic tea preference'], category='general', principal=self.owner)
        self.assertEqual((proposed['status'], proposed['blocker_reason'], proposed['enqueued_count']), ('blocked', 'category_denied', 0))
        self.assertEqual(self.store.candidate_list(), [])

    def test_explicit_batch_rechecks_revocation_after_receipt_before_enqueue(self):
        from palimpsest.candidate_capture import propose_candidates
        original = self.store.ingest_turn
        def revoke_after_receipt(**kwargs):
            result = original(**kwargs)
            self.policy(state='revoked')
            return result
        with patch.object(self.store, 'ingest_turn', side_effect=revoke_after_receipt):
            result = propose_candidates(self.store, 'synthetic prose', 'capture:race', ['synthetic response'], principal=self.owner)
        self.assertEqual(result['blocker_reason'], 'consent_revoked')
        self.assertEqual(self.store.candidate_list(), [])

    def test_unlinked_enqueue_honors_policy_and_scope_injection_rejected(self):
        self.policy(state='paused')
        with self.assertRaisesRegex(PermissionError, 'capture_paused'):
            self.call('candidate_enqueue', dict(content='synthetic', source='test'))
        for field in ['actor', 'workspace', 'namespace', 'principal']:
            with self.assertRaises(ValueError):
                self.call('capture_consent_inspect', {field: 'spoof'})

    def test_policy_write_and_audit_rollback_together(self):
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER fail_consent_audit BEFORE INSERT ON audit_events WHEN NEW.operation='capture_consent_set' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.policy(state='revoked')
        self.assertEqual(self.call('capture_consent_inspect')['version'], 0)

    def test_competing_policy_updates_have_one_version_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        def update(state):
            try:
                return self.policy(state=state, expected_version=0)
            except IdempotencyConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(update, ['paused', 'revoked']))
        self.assertEqual(len([r for r in results if r]), 1)
        self.assertEqual(len(self.call('capture_consent_history')['results']), 1)

    def test_validation_fails_without_policy_or_history_mutation(self):
        cases = [dict(state='unknown'), dict(retention='ephemeral'), dict(existing_history='erase'),
                 dict(denied_categories='preference'), dict(denied_categories=[None]),
                 dict(denied_categories=['Preference']), dict(expected_version=True),
                 dict(source='synthetic.person@example.test')]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.policy(**args)
        self.assertEqual(self.call('capture_consent_inspect')['version'], 0)
        self.assertEqual(self.call('capture_consent_history')['results'], [])

    def test_explicit_resume_is_new_version_not_rewrite(self):
        first = self.policy(state='revoked')
        self.assertEqual(self.call('ingest_turn', self.args)['reason'], 'consent_revoked')
        second = self.policy(state='active')
        result = self.call('ingest_turn', self.args)
        self.assertEqual(result['status'], 'candidate')
        self.assertEqual(result['evidence']['consent']['version'], 2)
        self.assertEqual(self.call('capture_consent_history')['results'], [second, first])

    def test_namespace_and_deployment_policy_isolation(self):
        self.policy(state='revoked')
        deployment = Identity('owner', 'other', 'w')
        self.assertEqual(self.call('capture_consent_inspect', principal=deployment)['version'], 0)
        other = Service(Store(self.path, namespace='other', workspace='w'), require_principal=True)
        self.assertEqual(other.dispatch('capture_consent_inspect', {}, principal=self.owner)['version'], 0)
        with self.assertRaises(PermissionError):
            self.call('capture_consent_inspect', principal=Identity('owner', 'deploy', 'wrong'))

    def test_denied_worker_checks_current_policy_even_when_running_as_admin(self):
        first = self.call('ingest_turn', self.args)
        self.policy(denied_categories=['preference'])
        self.assertEqual(self.store.candidate_worker_run(), [])
        self.assertIsNone(self.store.candidate_inspect(first['candidate_id'])['embedding'])

    def test_explicit_batch_enqueue_rolls_back_as_one_transaction(self):
        from palimpsest.candidate_capture import propose_candidates
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER fail_second_candidate BEFORE INSERT ON semantic_candidates WHEN NEW.content='synthetic second' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            propose_candidates(self.store, 'synthetic prose', 'capture:batch', ['synthetic first', 'synthetic second'], principal=self.owner)
        self.assertEqual(self.store.candidate_list(), [])

    def test_session_candidate_import_cannot_bypass_capture_controls(self):
        from palimpsest.session_handoff import session_export, session_import
        self.store.session_put('handoff-src', 'synthetic imported turn')
        document = session_export(self.store, 'handoff-src')['document']
        self.policy(state='revoked')
        with patch.object(self.store, 'candidate_enqueue') as enqueue:
            result = session_import(self.store, document, import_as_candidates=True, principal=self.owner)
        enqueue.assert_not_called()
        self.assertEqual(result['reason'], 'consent_revoked')
        with patch('palimpsest.session_handoff.session_import', return_value={'status': 'synthetic'}) as port:
            self.call('session_import', dict(document=document, import_as_candidates=True))
        self.assertEqual(port.call_args.kwargs['principal'], self.owner)

    def test_session_import_owner_binding_and_replay_are_not_provider_controlled(self):
        from palimpsest.session_handoff import session_export, session_import
        self.store.session_put('synthetic', 'synthetic imported preference')
        document = session_export(self.store, 'synthetic')['document']
        for principal in [self.owner, self.other, self.other]:
            result = session_import(self.store, document, import_as_candidates=True, principal=principal)
            self.assertEqual(result['candidates_enqueued'], 1)
        rows = self.store.candidate_list()
        self.assertEqual({row['agent'] for row in rows}, {'owner', 'other'})
        self.assertEqual(len(rows), 2)  # the repeated import replayed, it did not duplicate
        self.policy(state='revoked')
        owner_row = next(row for row in rows if row['agent'] == 'owner')
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.store.candidate_approve(owner_row['id'])

    def test_assigned_base_receipt_remains_original_after_revocation(self):
        import types
        code = assigned_base_source()
        if code is None:
            self.skipTest(
                'assigned-base source_turns %s is not present in this '
                'source-only snapshot' % ASSIGNED_BASE_COMMIT)
        module = types.ModuleType('palimpsest.issue14_base_capture')
        module.__package__ = 'palimpsest'
        exec(compile(code, 'issue14_assigned_base', 'exec'), module.__dict__)
        first = module.ingest(self.store, **self.args, principal=self.owner)
        self.assertNotIn('consent', first['evidence'])
        self.policy(state='revoked')
        self.assertEqual(self.call('ingest_turn', self.args), first)
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.call('candidate_approve', {'id': first['candidate_id']})


if __name__ == '__main__':
    unittest.main()
