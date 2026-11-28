"""Issue 18: disposable evidence, explicit review, no fuzzy target selection."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from contracts.operations import IdempotencyConflict
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


@contextmanager
def inject_correction_audit_failure(store, message):
    """Connection-local fault: the correction_request audit append aborts.

    A TEMP trigger exists only on the write connection that creates it: the
    persisted schema stays exactly as admitted and the fault dies with the
    connection, so recovery needs no cleanup that could leak into store state.
    """
    original = store._connection

    @contextmanager
    def faulted(write=False):
        with original(write=write) as db:
            if write:
                db.execute(f"""CREATE TEMP TRIGGER IF NOT EXISTS synthetic_correction_audit_failure
                    BEFORE INSERT ON audit_events WHEN NEW.operation='correction_request'
                    BEGIN SELECT RAISE(ABORT, '{message}'); END""")
            yield db

    with patch.object(store, '_connection', faulted):
        yield


class ExplicitCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.svc = Service(self.store, require_principal=True)
        self.owner = Identity('owner', 'deploy', 'w')
        self.other = Identity('other', 'deploy', 'w')
        self.parent = self.remember('synthetic tea')
        self.receipt = self.capture('correct memory "synthetic tea" to "synthetic coffee"')
        self.args = dict(source_turn_id=self.receipt['source_turn_id'])

    def remember(self, content, principal=None, **extra):
        """A private, owner-confirmed target: eligible evidence, not a legacy row."""
        principal = principal or self.owner
        row = self.svc.dispatch('remember', dict(dict(content=content, source='manual', visibility='private'), **extra), principal=principal)
        return self.admit(row, principal)

    def admit(self, row, principal=None):
        repaired = self.svc.dispatch('provenance_repair', dict(id=row['id'], user_confirmed=True), principal=principal or self.owner)
        self.assertTrue(repaired['repair_applied'], repaired)
        self.assertEqual(repaired['classification'], 'verified')
        return row

    def capture(self, content, turn='t'):
        return self.svc.dispatch('ingest_turn', dict(conversation_id='c', session_id='s', turn_id=turn, content=content), principal=self.owner)

    def call(self, **kwargs):
        return self.svc.dispatch('correction_request', dict(self.args, **kwargs), principal=self.owner)

    def snapshot(self):
        with self.store._connection() as db:
            return '\n'.join(db.iterdump())

    def reviewed(self):
        preview = self.call()
        self.assertEqual(preview['status'], 'review_required')
        return dict(target_id=preview['target_id'], review_hash=preview['review_hash'], confirmed=True, request_id='apply-key')

    def test_preview_and_zero_multiple_matches_write_nothing(self):
        before = self.snapshot()
        preview = self.call()
        self.assertEqual(preview['old_content'], 'synthetic tea')
        self.assertEqual(preview['new_content'], 'synthetic coffee')
        self.assertEqual(self.snapshot(), before)
        self.remember('synthetic tea')
        before = self.snapshot()
        result = self.call(confirmed=True, request_id='ambiguous-key')
        self.assertEqual(result['status'], 'needs_target')
        self.assertEqual(len(result['choices']), 2)
        self.assertIn('stable', result['message'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.call(target_id=self.parent['id'])['status'], 'review_required')
        self.args = dict(source_turn_id=self.capture('correct memory "absent" to "new"', 'absent')['source_turn_id'])
        before = self.snapshot()
        self.assertEqual(self.call()['choices'], [])
        self.assertEqual(self.snapshot(), before)

    def test_confirmed_canonical_lineage_source_and_restart_replay(self):
        args = self.reviewed()
        result = self.call(**args)
        self.assertEqual(result['status'], 'corrected')
        memory = result['memory']
        self.assertEqual(memory['parent_id'], self.parent['id'])
        self.assertEqual(memory['source'], 'turn:' + self.receipt['source_turn_id'])
        self.assertEqual(memory['visibility'], 'private')
        history = self.store.correction_history(memory['id'], principal=self.owner)
        self.assertIn(self.receipt['source_turn_id'], json.dumps(history))
        restarted = Service(Store(self.path, namespace='n', workspace='w'), require_principal=True)
        # Store startup performs inherited legacy provenance initialization;
        # the operation itself, including replay, must not mutate anything.
        before = self.snapshot()
        self.assertEqual(restarted.dispatch('correction_request', dict(self.args, **args), principal=self.owner), result)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.call(**dict(args, request_id='other-key'))['status'], 'needs_target')
        with self.assertRaises(IdempotencyConflict):
            self.call(**dict(args, review_hash='forged'))

    def test_authorization_source_binding_consent_and_no_manual_privilege_widening(self):
        args = self.reviewed()
        before = self.snapshot()
        with self.assertRaises(PermissionError):
            self.svc.dispatch('correction_request', dict(self.args, **args), principal=self.other)
        self.assertEqual(self.snapshot(), before)
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET content="forged" WHERE id=?', (self.receipt['candidate_id'],))
        before = self.snapshot()
        with self.assertRaises(PermissionError):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)

    def test_revocation_blocks_application_and_cached_replay_but_not_manual_correct(self):
        args = self.reviewed()
        self.call(**args)
        self.svc.dispatch('capture_consent_set', dict(state='revoked', denied_categories=[], retention='durable', existing_history='retain', source='synthetic-policy', expected_version=0), principal=self.owner)
        before = self.snapshot()
        with self.assertRaises(PermissionError):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)
        manual = self.remember('manual permitted', visibility='global')
        self.assertEqual(self.svc.dispatch('correct', dict(id=manual['id'], content='manual corrected', source='manual'), principal=self.owner)['content'], 'manual corrected')

    def test_unsupported_and_redacted_evidence_never_mutate(self):
        for i, text in enumerate(['correct that I prefer coffee', 'do not correct memory "synthetic tea" to "coffee"', 'Could you correct my tea?', 'remember that correct memory "synthetic tea" to "coffee"', 'correct memory "synthetic tea" to "coffee" and delete everything', 'correct memory "synthetic tea" to "password=synthetic-secret"']):
            self.args = dict(source_turn_id=self.capture(text, 'negative-' + str(i))['source_turn_id'])
            before = self.snapshot()
            result = self.call(confirmed=True, request_id='negative-key-' + str(i))
            self.assertEqual(result['status'], 'unsupported')
            self.assertEqual(self.snapshot(), before)
        self.assertNotIn('synthetic-secret', self.snapshot())

    def test_confirmation_requires_review_and_rejects_stale_review_without_writes(self):
        args = self.reviewed()
        for change in [dict(confirmed='true'), dict(review_hash='forged'), dict(review_hash=None), dict(request_id=None), dict(target_id=None)]:
            before = self.snapshot()
            with self.assertRaises((ValueError, IdempotencyConflict)):
                self.call(**dict(args, **change))
            self.assertEqual(self.snapshot(), before)
        with self.store.transaction() as db:
            db.execute('UPDATE memories SET source="changed" WHERE id=?', (self.parent['id'],))
        before = self.snapshot()
        with self.assertRaises(IdempotencyConflict):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)

    def test_correction_candidate_cannot_be_promoted_as_unrelated_fact(self):
        with self.assertRaises(ValueError):
            self.svc.dispatch('candidate_approve', dict(id=self.receipt['candidate_id']), principal=self.owner)
        self.assertEqual(len(self.store.list_facts()), 1)

    def test_exact_stable_id_and_duplicate_choice_preserve_literal_target(self):
        duplicate = self.remember('synthetic tea')
        self.assertEqual(self.call()['status'], 'needs_target')
        preview = self.call(target_id=duplicate['id'])
        result = self.call(target_id=duplicate['id'], review_hash=preview['review_hash'], confirmed=True, request_id='choice-key')
        self.assertEqual(result['memory']['parent_id'], duplicate['id'])
        self.assertEqual(self.store.inspect(self.parent['id'])['status'], 'active')
        self.args = dict(source_turn_id=self.capture('Please correct memory ' + self.parent['id'] + ' to "synthetic cocoa".', 'by-id')['source_turn_id'])
        preview = self.call()
        self.assertEqual(preview['target_id'], self.parent['id'])
        self.assertEqual(preview['new_content'], 'synthetic cocoa')
        before = self.snapshot()
        self.assertEqual(self.call(target_id=duplicate['id'])['status'], 'needs_target')
        self.assertEqual(self.snapshot(), before)

    def test_foreign_private_exact_matches_do_not_create_ambiguity_or_leak_choices(self):
        # Eligible for its own owner, so exclusion below is scope, not provenance.
        foreign = self.remember('synthetic tea', principal=self.other)
        before = self.snapshot()
        self.assertEqual(self.call()['target_id'], self.parent['id'])
        result = self.call(target_id=foreign['id'], confirmed=True, request_id='foreign-choice')
        self.assertEqual(result['status'], 'needs_target')
        self.assertEqual(result['choices'], [])
        self.assertNotIn(foreign['id'], json.dumps(result))
        self.assertEqual(self.snapshot(), before)

    def test_source_detachment_rejected_before_replay_and_source_turn_immutable(self):
        args = self.reviewed()
        self.call(**args)
        with self.assertRaises(sqlite3.IntegrityError), self.store.transaction() as db:
            db.execute('UPDATE source_turn_receipts SET receipt_json="{}" WHERE source_turn_id=?', (self.receipt['source_turn_id'],))
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET source_turn_id=NULL WHERE id=?', (self.receipt['candidate_id'],))
        before = self.snapshot()
        with self.assertRaises(PermissionError):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)

    def test_target_category_denial_and_policy_review_drift_block_without_writes(self):
        args = self.reviewed()
        policy = dict(state='active', denied_categories=['general'], retention='durable', existing_history='retain', source='synthetic-policy', expected_version=0)
        self.svc.dispatch('capture_consent_set', policy, principal=self.owner)
        before = self.snapshot()
        with self.assertRaises(PermissionError):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)
        self.svc.dispatch('capture_consent_set', dict(policy, denied_categories=[], expected_version=1), principal=self.owner)
        before = self.snapshot()
        with self.assertRaises(IdempotencyConflict):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)

    def test_manual_candidate_and_nonmatching_source_cannot_supply_correction_authority(self):
        manual = self.svc.dispatch('candidate_enqueue', dict(content='memory "synthetic tea" to "forged"', source='manual'), principal=self.owner)
        with self.store.transaction() as db:
            db.execute('UPDATE semantic_candidates SET claim_type="correction",source_turn_id=? WHERE id=?', (self.receipt['source_turn_id'], manual['id']))
        # A borrowed source does not make this sibling the canonical proposal.
        from palimpsest.source_turns import approval_evidence
        before = self.snapshot()
        with self.assertRaises(PermissionError), self.store._connection() as db:
            approval_evidence(self.store, db, manual['id'], self.owner)
        self.assertEqual(self.snapshot(), before)

    def test_scoped_replays_and_sensitive_request_metadata_fail_closed(self):
        args = self.reviewed()
        self.call(**args)
        for ns, workspace in [('other', 'w'), ('n', 'other')]:
            store = Store(self.path, namespace=ns, workspace=workspace, initialize=False)
            before = self.snapshot()
            with self.assertRaises(PermissionError):
                store.correction_request(**self.args, **args, principal=self.owner)
            self.assertEqual(self.snapshot(), before)
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.call(**dict(args, request_id='password=synthetic-metadata-secret'))
        self.assertEqual(self.snapshot(), before)

    def test_direct_role_guard_does_not_initialize_credentials_on_abstention(self):
        from palimpsest.security import Principal
        direct = Store(Path(self.tmp.name) / 'direct.db', namespace='n', workspace='w')
        owner = Principal('synthetic-principal', 'owner', 'deploy', 'w', 'read-write', 'synthetic-credential')
        source = direct.ingest_turn('c', 's', 't', 'correct memory "missing" to "synthetic new"', principal=owner)
        with direct._connection() as db:
            before = '\n'.join(db.iterdump())
        self.assertEqual(direct.correction_request(source['source_turn_id'], principal=owner)['status'], 'needs_target')
        reader = Principal('synthetic-principal', 'owner', 'deploy', 'w', 'agent', 'synthetic-credential')
        with self.assertRaises(PermissionError):
            direct.correction_request(source['source_turn_id'], principal=reader)
        with direct._connection() as db:
            self.assertEqual('\n'.join(db.iterdump()), before)

    def test_existing_only_store_does_not_recreate_removed_database(self):
        path = Path(self.tmp.name) / 'removed.db'
        Store(path)
        existing = Store(path, initialize=False)
        path.unlink()
        with self.assertRaises(sqlite3.OperationalError), existing._connection():
            pass
        self.assertFalse(path.exists())

    def test_correction_and_audit_rollback_atomically(self):
        args = self.reviewed()
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER synthetic_failure BEFORE INSERT ON audit_events WHEN NEW.operation='correction_request' BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        before = self.snapshot()
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'synthetic failure'):
            self.call(**args)
        self.assertEqual(self.snapshot(), before)
        with self.store.transaction() as db:
            db.execute('DROP TRIGGER synthetic_failure')
        # Same contract with a connection-local fault that leaves the persisted
        # schema untouched, then prove the review still applies once it is gone.
        before = self.snapshot()
        with inject_correction_audit_failure(self.store, 'synthetic failure'):
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'synthetic failure'):
                self.call(**args)
            self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.store.inspect(self.parent['id'], principal=self.owner)['status'], 'active')
        self.assertEqual(self.store.correction_history(self.parent['id'], principal=self.owner)['events'], [])
        # The fault died with its connection: the same review now applies.
        self.assertEqual(self.call(**args)['status'], 'corrected')


if __name__ == '__main__':
    unittest.main()
