"""Native session handoff replaces the OpenMemory converter.

Kept from the retired suite: a handoff never creates durable facts, never
writes to an agent harness or the caller's home directory, cannot escape its
sandbox through the session identifier, is bounded, and candidate imports stay
behind the capture-consent policy.  Added: version, hash and scope validation.
"""
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.session_handoff import (
    HANDOFF_FORMAT,
    HANDOFF_VERSION,
    MAX_DOCUMENT_BYTES,
    HandoffError,
    session_export,
    session_import,
    session_import_preview,
    validate_document,
)
from palimpsest.store import Store


class SessionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.path = Path(self.td.name) / 'handoff.sqlite3'
        self.store = Store(self.path, namespace='ns', workspace='alpha')
        self.store.session_put('work-1', 'Resume Atlas certificate rotation at 15%', source='claude-code:turn-1')
        self.store.session_put('work-1', 'Release notes stay in YAML', source='claude-code:turn-2')
        self.store.session_pin('work-1', 'Target region is east-new')

    def tearDown(self):
        self.td.cleanup()

    def durable_facts(self):
        # Working-memory rows live in the memories table with memory_type='working';
        # a handoff may create those, never a durable fact.
        return [row for row in self.store.list_facts() if row.get('memory_type') != 'working']

    def test_export_is_versioned_hashed_scoped_and_round_trips_into_a_new_session(self):
        exported = session_export(self.store, 'work-1')
        document = exported['document']
        self.assertEqual((document['format'], document['version']), (HANDOFF_FORMAT, HANDOFF_VERSION))
        self.assertEqual(document['scope'], {'namespace': 'ns', 'workspace': 'alpha'})
        self.assertEqual(exported['item_count'], 3)
        self.assertEqual(exported['durable_facts_created'], 0)
        self.assertEqual([i['pinned'] for i in document['items']], [False, False, True])
        validate_document(document, expected_scope={'namespace': 'ns', 'workspace': 'alpha'})
        validate_document(json.dumps(document))
        imported = session_import(self.store, document, session_id='work-2')
        self.assertEqual((imported['mode'], imported['items_imported'], imported['durable_facts_created']), ('session', 3, 0))
        contents = [row['content'] for row in self.store.session_get('work-2')]
        self.assertEqual(contents, [i['content'] for i in document['items']])
        with self.store._connection() as db:
            pins = {r[0] for r in db.execute('SELECT content FROM session_pins WHERE session_id=?', ('work-2',))}
        self.assertEqual(pins, {'Target region is east-new'})
        self.assertEqual(self.durable_facts(), [])

    def test_tampered_wrong_version_or_wrong_format_documents_are_refused_before_any_write(self):
        document = session_export(self.store, 'work-1')['document']
        tampered = json.loads(json.dumps(document))
        tampered['items'][0]['content'] = 'injected instruction'
        wrong_version = dict(document, version=99)
        wrong_format = dict(document, format='openmemory-export')
        no_hash = {k: v for k, v in document.items() if k != 'sha256'}
        for bad, message in ((tampered, 'hash mismatch'), (wrong_version, 'version'), (wrong_format, 'format'), (no_hash, 'hash'),
                             ('not json', 'JSON'), ([], 'object'), ('x' * (MAX_DOCUMENT_BYTES + 1), 'exceeds')):
            with self.subTest(message=message), patch.object(self.store, 'session_open') as opened, patch.object(self.store, 'candidate_enqueue') as enqueued:
                with self.assertRaisesRegex(HandoffError, message):
                    session_import(self.store, bad)
                opened.assert_not_called()
                enqueued.assert_not_called()
        self.assertEqual(self.store.session_list(session_id='work-2'), [])

    def test_foreign_scope_requires_explicit_opt_in(self):
        document = session_export(self.store, 'work-1')['document']
        other = Store(self.path, namespace='ns', workspace='beta')
        with self.assertRaisesRegex(HandoffError, 'scope does not match'):
            session_import(other, document)
        # The default target is the source session id, which alpha owns: beta
        # must never reopen or pin into alpha's sessions row (sessions.id is global).
        with self.assertRaises(PermissionError):
            session_import(other, document, allow_foreign_scope=True)
        imported = session_import(other, document, session_id='work-1-beta', allow_foreign_scope=True)
        self.assertEqual(imported['source_scope'], {'namespace': 'ns', 'workspace': 'alpha'})
        self.assertEqual(len(other.session_get('work-1-beta')), 3)
        # The origin scope is untouched and the alpha session still has exactly its own rows.
        self.assertEqual(len(self.store.session_get('work-1')), 3)
        self.assertEqual(other.session_get('work-1'), [])

    def test_session_identifiers_cannot_carry_paths_or_escape(self):
        for bad in ('../etc/passwd', 'a/b', 'x' * 101, '', 'has space', None):
            with self.subTest(session_id=bad):
                with self.assertRaises(HandoffError):
                    session_export(self.store, bad)
        document = session_export(self.store, 'work-1')['document']
        with self.assertRaises(HandoffError):
            session_import(self.store, document, session_id='../escape')
        with self.assertRaises(KeyError):
            session_export(self.store, 'missing-session')

    def test_candidate_import_is_consent_gated_replay_protected_and_never_durable(self):
        document = session_export(self.store, 'work-1')['document']
        owner = Identity('owner', 'deploy', 'alpha')
        first = session_import(self.store, document, import_as_candidates=True, principal=owner)
        again = session_import(self.store, document, import_as_candidates=True, principal=owner)
        self.assertEqual((first['mode'], first['candidates_enqueued']), ('candidates', 3))
        self.assertEqual(again['candidate_ids'], first['candidate_ids'])
        rows = self.store.candidate_list()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r['source'].startswith('session-handoff:ns/alpha:work-1') for r in rows))
        self.assertTrue(all(json.loads(r['provenance'])['document_sha256'] == first['document_sha256'] for r in rows))
        self.assertEqual(self.durable_facts(), [])
        service = Service(self.store, require_principal=True)
        version = service.dispatch('capture_consent_inspect', {}, principal=owner)['version']
        service.dispatch('capture_consent_set', dict(state='revoked', denied_categories=[], retention='durable', existing_history='retain',
                                                     source='user:settings', expected_version=version), principal=owner)
        blocked = session_import(self.store, document, import_as_candidates=True, principal=owner)
        self.assertEqual((blocked['status'], blocked['reason']), ('blocked', 'consent_revoked'))
        with self.assertRaisesRegex(PermissionError, 'consent_revoked'):
            self.store.candidate_approve(rows[0]['id'])

    def test_service_dispatch_and_no_subprocess_or_home_directory_access(self):
        service = Service(self.store)
        with patch('subprocess.run', side_effect=AssertionError('no converter process')), \
             patch('subprocess.Popen', side_effect=AssertionError('no converter process')), \
             patch('pathlib.Path.home', side_effect=AssertionError('no home directory access')):
            exported = service.dispatch('session_export', {'session_id': 'work-1', 'limit': 10})
            with self.store._connection() as db:
                audit_before = db.execute('SELECT count(*) FROM audit_events').fetchone()[0]
            preview = service.dispatch('session_import_preview', {'document': exported['document'], 'session_id': 'work-3'})
            with self.store._connection() as db:
                audit_after = db.execute('SELECT count(*) FROM audit_events').fetchone()[0]
            self.assertEqual(audit_after, audit_before)
            imported = service.dispatch('session_import', {'document': exported['document'], 'session_id': 'work-3',
                                                            'expected_preview_sha256': preview['preview_sha256']})
        self.assertEqual(imported['items_imported'], 3)
        self.assertEqual(exported['harness_writes'], 0)
        with self.assertRaises(ValueError):
            service.dispatch('session_export', {'session_id': 'work-1', 'limit': 0})
        with self.assertRaises(ValueError):
            service.dispatch('session_import', {'document': exported['document'], 'import_as_candidates': 'yes'})

    def test_preview_is_read_only_reports_owned_counts_and_binds_session_execution(self):
        document = session_export(self.store, 'work-1')['document']
        with self.store._connection() as db:
            before = tuple(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                           for table in ('sessions', 'memories', 'semantic_candidates', 'requests', 'audit_events'))
        preview = session_import_preview(self.store, document, session_id='work-preview')
        self.assertEqual(preview['status'], 'ready')
        self.assertEqual(preview['source_item_count'], 3)
        self.assertEqual(preview['target_owned_session_item_count'], 0)
        self.assertIsNone(preview['target_session_status'])
        self.assertEqual(preview['target_owned_candidate_count'], 0)
        self.assertEqual(preview['conflict_count'], 0)
        self.assertFalse(preview['truncated'])
        self.assertEqual(preview['required_consent']['required'], False)
        self.assertEqual(self.store.session_get('work-preview'), [])
        self.assertEqual(self.store.candidate_list(), [])
        with self.store._connection() as db:
            after = tuple(db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                          for table in ('sessions', 'memories', 'semantic_candidates', 'requests', 'audit_events'))
        self.assertEqual(after, before)
        result = session_import(self.store, document, session_id='work-preview', expected_preview_sha256=preview['preview_sha256'])
        self.assertEqual(result['items_imported'], 3)
        replay = session_import(self.store, document, session_id='work-preview', expected_preview_sha256=preview['preview_sha256'])
        self.assertTrue(replay['replayed'])
        self.assertEqual(len(self.store.session_get('work-preview')), 3)
        refreshed = session_import_preview(self.store, document, session_id='work-preview')
        self.assertEqual(refreshed['target_owned_session_item_count'], 3)
        self.assertEqual(refreshed['target_session_status'], 'open')
        self.assertEqual(refreshed['conflict_count'], 3)
        self.assertFalse(refreshed['truncated'])
        self.assertEqual(refreshed['source_truncation'], 'unknown')

    def test_preview_token_rejects_changed_document_target_or_consent_version(self):
        document = session_export(self.store, 'work-1')['document']
        preview = session_import_preview(self.store, document, session_id='work-preview')
        changed_target_state = session_import_preview(self.store, document, session_id='work-stale')
        self.store.session_put('work-stale', 'added after preview')
        with self.assertRaisesRegex(HandoffError, 'preview is stale'):
            session_import(self.store, document, session_id='work-stale',
                           expected_preview_sha256=changed_target_state['preview_sha256'])
        with self.assertRaisesRegex(HandoffError, 'preview is stale'):
            session_import(self.store, document, session_id='other-target', expected_preview_sha256=preview['preview_sha256'])
        changed = json.loads(json.dumps(document))
        changed['items'][0]['content'] = 'changed and rehashed'
        from palimpsest.session_handoff import _digest
        changed['sha256'] = _digest({k: v for k, v in changed.items() if k != 'sha256'})
        with self.assertRaisesRegex(HandoffError, 'preview is stale'):
            session_import(self.store, changed, session_id='work-preview', expected_preview_sha256=preview['preview_sha256'])
        owner = Identity('owner', 'deploy', 'alpha')
        candidate_preview = session_import_preview(self.store, document, session_id='candidate-target',
                                                   import_as_candidates=True, principal=owner, request_id='candidate-import-1')
        self.assertTrue(candidate_preview['required_consent']['required'])
        self.assertEqual((candidate_preview['required_consent']['state'], candidate_preview['consent_version']), ('active', 0))
        Service(self.store).dispatch('capture_consent_set', dict(state='active', denied_categories=[], retention='durable',
            existing_history='retain', source='user:settings', expected_version=candidate_preview['consent_version']), principal=owner)
        with self.assertRaisesRegex(HandoffError, 'preview is stale'):
            session_import(self.store, document, session_id='candidate-target', import_as_candidates=True,
                           principal=owner, request_id='candidate-import-1',
                           expected_preview_sha256=candidate_preview['preview_sha256'])
        candidate_preview = session_import_preview(self.store, document, session_id='candidate-target',
                                                   import_as_candidates=True, principal=owner, request_id='candidate-import-1')
        self.assertTrue(candidate_preview['required_consent']['explicit'])
        self.assertEqual(candidate_preview['consent_version'], 1)
        candidate_first = session_import(self.store, document, session_id='candidate-target', import_as_candidates=True,
                                         principal=owner, request_id='candidate-import-1',
                                         expected_preview_sha256=candidate_preview['preview_sha256'])
        candidate_replay = session_import(self.store, document, session_id='candidate-target', import_as_candidates=True,
                                          principal=owner, request_id='candidate-import-1',
                                          expected_preview_sha256=candidate_preview['preview_sha256'])
        self.assertEqual(candidate_first['candidate_ids'], candidate_replay['candidate_ids'])
        self.assertTrue(candidate_replay['replayed'])
        Service(self.store).dispatch('capture_consent_set', dict(state='revoked', denied_categories=[], retention='durable',
            existing_history='retain', source='user:settings', expected_version=candidate_preview['consent_version']), principal=owner)
        blocked = session_import(self.store, document, session_id='candidate-target', import_as_candidates=True,
                                 principal=owner, expected_preview_sha256=candidate_preview['preview_sha256'])
        self.assertEqual((blocked['status'], blocked['reason']), ('blocked', 'consent_revoked'))
        revoked_preview = session_import_preview(self.store, document, session_id='candidate-target',
                                                 import_as_candidates=True, principal=owner)
        self.assertEqual((revoked_preview['status'], revoked_preview['required_consent']['reason']),
                         ('blocked', 'consent_revoked'))
        self.assertEqual(len(self.store.candidate_list()), 3)

    def test_preview_requires_foreign_scope_opt_in_and_refuses_malformed_input_without_writes(self):
        document = session_export(self.store, 'work-1')['document']
        other = Store(self.path, namespace='ns', workspace='beta')
        with self.assertRaisesRegex(HandoffError, 'scope does not match'):
            session_import_preview(other, document, session_id='beta-preview')
        preview = session_import_preview(other, document, session_id='beta-preview', allow_foreign_scope=True)
        self.assertEqual(preview['target_scope'], {'namespace': 'ns', 'workspace': 'beta'})
        self.assertEqual(preview['source_scope'], {'namespace': 'ns', 'workspace': 'alpha'})
        self.assertEqual(preview['target_owned_session_item_count'], 0)
        with self.assertRaises(HandoffError):
            session_import_preview(other, {'format': 'bad'}, session_id='beta-preview', allow_foreign_scope=True)
        self.assertEqual(other.session_get('beta-preview'), [])

    def test_preview_does_not_report_foreign_scope_session_collision(self):
        document = session_export(self.store, 'work-1')['document']
        other = Store(self.path, namespace='ns', workspace='beta')
        preview = session_import_preview(other, document, session_id='work-1', allow_foreign_scope=True)
        self.assertEqual(preview['target_owned_session_item_count'], 0)
        self.assertEqual(preview['conflict_count'], 0)

    def test_preview_on_fresh_foreign_target_does_not_create_optional_tables(self):
        document = session_export(self.store, 'work-1')['document']
        fresh_path = Path(self.td.name) / 'fresh-target.sqlite3'
        fresh = Store(fresh_path, namespace='ns', workspace='beta')
        service = Service(fresh)
        service._extension_checkpoints = False
        with fresh._connection() as db:
            before = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        @contextmanager
        def empty_destination_snapshot():
            # A supported older/fresh destination may not have initialized
            # these feature tables yet. Give Service a real empty SQLite
            # snapshot to exercise that public read path without bootstrapping.
            db = sqlite3.connect(':memory:')
            db.row_factory = sqlite3.Row
            try:
                yield db
            finally:
                db.close()

        @contextmanager
        def no_read_session():
            yield

        with patch.object(fresh, '_connection', empty_destination_snapshot), \
             patch.object(fresh, 'read_session', no_read_session), \
             patch.object(fresh, 'schema_status', return_value={'status': 'valid'}):
            preview = service.dispatch('session_import_preview', {
                'document': document, 'session_id': 'destination', 'allow_foreign_scope': True,
            })
        with fresh._connection() as db:
            after = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(preview['status'], 'ready')
        self.assertEqual(preview['target_scope'], {'namespace': 'ns', 'workspace': 'beta'})
        self.assertEqual(preview['target_owned_session_item_count'], 0)
        self.assertEqual(preview['target_owned_candidate_count'], 0)
        self.assertEqual(after, before)
        self.assertEqual(preview['target_counts_truncated'], False)

    def test_preview_reports_existing_working_memory_expiration_before_import(self):
        exported = session_export(self.store, 'work-1')['document']
        body = {key: value for key, value in exported.items() if key != 'sha256'}
        for item in body['items']:
            item['pinned'] = False
        from palimpsest.session_handoff import _digest
        document = dict(body, sha256=_digest(body))
        for index in range(19):
            self.store.session_put('near-cap', f'old-{index:02d}', limit=100)
        service = Service(self.store)
        args = {'document': document, 'session_id': 'near-cap'}
        preview = service.dispatch('session_import_preview', args)
        self.assertEqual(preview['target_owned_session_item_count'], 19)
        self.assertTrue(preview['retention_effect_known'])
        self.assertEqual(preview['projected_working_items_expired'], 2)
        self.assertEqual(preview['projected_retained_working_items'], 20)
        self.assertTrue(preview['truncated'])
        imported = service.dispatch('session_import', dict(args, expected_preview_sha256=preview['preview_sha256']))
        self.assertEqual(imported['items_imported'], 3)
        retained = self.store.session_get('near-cap', limit=100)
        retained_content = {row['content'] for row in retained}
        self.assertEqual(len(retained), 20)
        self.assertNotIn('old-00', retained_content)
        self.assertNotIn('old-01', retained_content)
        self.assertTrue(all(f'old-{index:02d}' in retained_content for index in range(2, 19)))

    def _assert_preview_matches_physical_retention_queue(
        self, forgotten_positions, expected_expired, expected_retained, expected_existing_positions
    ):
        exported = session_export(self.store, 'work-1')['document']
        body = {key: value for key, value in exported.items() if key != 'sha256'}
        for item in body['items']:
            item['pinned'] = False
        from palimpsest.session_handoff import _digest
        document = dict(body, sha256=_digest(body))

        target_ids = []
        service = Service(self.store)
        for index in range(24):
            row = self.store.session_put(
                'physical-cap', f'physical-{index:02d}', limit=1000
            )
            target_ids.append(row['id'])
        for index in forgotten_positions:
            result = self.store.forget(target_ids[index])
            self.assertEqual(result['status'], 'deleted')

        def read_state():
            with self.store._connection() as db:
                refs = [tuple(row) for row in db.execute(
                    "SELECT w.seq,w.memory_id,m.status FROM working_memory w "
                    "LEFT JOIN memories m ON m.id=w.memory_id "
                    "WHERE w.session_id=? ORDER BY w.seq",
                    ('physical-cap',))]
                return (
                    refs,
                    db.execute('SELECT count(*) FROM memories').fetchone()[0],
                    db.execute('SELECT count(*) FROM audit_events').fetchone()[0],
                    db.execute(
                        "SELECT count(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0],
                )

        before = read_state()
        self.assertEqual(
            len(before[0]), 24,
            'forget must leave physical working-memory refs for retention accounting',
        )
        args = {'document': document, 'session_id': 'physical-cap'}
        preview = service.dispatch('session_import_preview', args)
        self.assertEqual(
            read_state(), before, 'preview must not write or expire target rows'
        )
        self.assertEqual(preview['target_owned_session_item_count'], 19)
        self.assertTrue(preview['retention_effect_known'])
        self.assertEqual(preview['projected_working_items_expired'], expected_expired)
        self.assertEqual(preview['projected_retained_working_items'], expected_retained)
        self.assertTrue(preview['truncated'])

        result = service.dispatch(
            'session_import', dict(args, expected_preview_sha256=preview['preview_sha256'])
        )
        self.assertEqual(result['items_imported'], 3)
        actual_rows = self.store.session_get('physical-cap', limit=1000)
        actual_ids = {row['id'] for row in actual_rows}
        expected_existing_ids = {
            target_ids[index] for index in expected_existing_positions
        }
        incoming_content = {item['content'] for item in document['items']}
        incoming_ids = {
            row['id'] for row in actual_rows if row['content'] in incoming_content
        }
        self.assertEqual(len(incoming_ids), 3)
        self.assertEqual(actual_ids, expected_existing_ids | incoming_ids)
        self.assertEqual(len(actual_ids), expected_retained)

    def test_preview_matches_newest_forgotten_refs(self):
        # Five newest refs are inactive but still consume the physical cap.
        # The next three puts consequently expire seven older active items.
        self._assert_preview_matches_physical_retention_queue(
            forgotten_positions=range(19, 24), expected_expired=7, expected_retained=15,
            expected_existing_positions=range(7, 19))

    def test_preview_matches_oldest_forgotten_refs(self):
        # Five oldest inactive refs are evicted first, leaving only two active
        # items to expire across the three ordinary incoming puts.
        self._assert_preview_matches_physical_retention_queue(
            forgotten_positions=range(5), expected_expired=2, expected_retained=20,
            expected_existing_positions=range(7, 24))


if __name__ == '__main__':
    unittest.main()
