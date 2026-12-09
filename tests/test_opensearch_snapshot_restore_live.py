"""Opt-in native snapshot/restore against a disposable loopback OpenSearch node.

Set PALIMPSEST_TEST_OPENSEARCH_PORT=19273. The default host is 127.0.0.1;
PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST=127.0.0.2 selects a separate local
disposable node. Each snapshot and restore runs on the selected node. Set
PALIMPSEST_TEST_OPENSEARCH_REPOSITORY to its exact private path.repo root;
these tests do not configure or restart nodes.
Hosted acceptance also sets PALIMPSEST_REQUIRE_ISOLATED_RESTORE=1, which
requires the separate restore address and verifies a different cluster UUID.
"""
import hashlib
import json
import os
import secrets
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.opensearch_restore_fixture import RestoreFixture
from tests.test_opensearch_authority import Embeddings

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
_START = '2026-01-01T00:00:00Z'
_EDIT = '2026-02-01T00:00:00Z'


@unittest.skipUnless(_PORT, 'requires explicit opt-in to disposable snapshot/restore')
class OpenSearchSnapshotRestoreTests(unittest.TestCase):
    def _auxiliary(self, kind):
        fixture = RestoreFixture(self, _PORT, os.environ.get(
            'PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST', '127.0.0.1'))
        fixture.assert_absent('/' + fixture.source.index, 'index_not_found_exception')
        self.addCleanup(fixture.cleanup, '/' + fixture.source.index, 'index_not_found_exception')
        source = kind(fixture.source, 'restore-test', 'synthetic')
        source.initialize()
        self.assertIs(fixture.source._request('PUT', '/_settings', {
            'index': {'number_of_replicas': 0},
        })['acknowledged'], True)
        return fixture, source

    def test_restored_authority_and_evidence_preserve_current_reference(self):
        from palimpsest.opensearch_provenance import OpenSearchProvenanceService

        fixture = RestoreFixture(self, _PORT, os.environ.get(
            'PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST', '127.0.0.1'), with_evidence=True)
        guard = patch('sqlite3.connect', side_effect=AssertionError('no SQLite'))
        guard.start()
        self.addCleanup(guard.stop)
        namespace, workspace = 'restore-test', 'synthetic'
        authority = OpenSearchAuthority(fixture.source, Embeddings(), namespace, workspace)
        evidence = OpenSearchProvenanceService(fixture.evidence_source, namespace, workspace)
        fixture.initialize(authority)
        fixture.initialize(evidence)

        content = 'Copper Orchid recovery charter'
        source_ref = 'fixture://evidence'
        original = authority.remember(content, 'fixture:original', t_valid=_START)
        ident = original['id']
        digest = hashlib.sha256(content.encode()).hexdigest()

        def append(evidence_id, version):
            body = 'Synthetic evidence: ' + evidence_id
            evidence.append(evidence_id, content=body, source=source_ref, source_id=ident,
                            provenance={'source_hash': digest, 'source_version': version}, request_id=evidence_id)
            return body

        append('old-revision', '1')
        # Same content and hash: only the revision distinguishes the older binding.
        current = authority.correct(ident, content, 'fixture:corrected', 1, t_valid=_EDIT)
        self.assertEqual(current['revision'], 2)
        body = append('current', '2')
        append('marked-stale', '2')
        stale = evidence.stale_revalidate('marked-stale', source_hash='0' * 64, request_id='mark-stale')
        self.assertIs(stale['eligible'], False)

        expected_authority = fixture.documents(fixture.source)
        expected_evidence = fixture.documents(fixture.evidence_source)
        self.assertEqual(len(expected_evidence), 3)
        # Quiescent inputs, not a claim that native snapshots are atomic across indices.
        fixture.snapshot()
        forgotten = authority.forget(ident, 2)
        self.assertEqual((forgotten['revision'], forgotten['status']), (3, 'deleted'))
        closed = evidence.close('current', request_id='close-after-snapshot')
        self.assertEqual((closed['revision'], closed['status']), (2, 'closed'))
        divergent_authority = fixture.documents(fixture.source)
        divergent_evidence = fixture.documents(fixture.evidence_source)
        self.assertNotEqual(divergent_authority, expected_authority)
        self.assertNotEqual(divergent_evidence, expected_evidence)

        fixture.restore()
        fixture.assert_distinct_indices()
        restored = OpenSearchAuthority(fixture.destination, Embeddings(), namespace, workspace)
        restored.verify()  # Never initialize or repair either destination.
        restored_evidence = OpenSearchProvenanceService(fixture.evidence_destination, namespace, workspace)
        # A different workspace cannot reopen the restored evidence index even
        # when it knows the exact physical destination name and evidence ID.
        foreign = OpenSearchProvenanceService(fixture.evidence_destination, namespace, 'other-workspace')
        with self.assertRaises(ValueError):
            foreign.read('current')
        reader, writer = (secrets.token_urlsafe(32) for _ in range(2))
        app = create_authority_app(restored, AuthorityCredentials(reader, writer, workspace),
                                   provenance_service=restored_evidence)
        binding = {'source_id': ident, 'source_hash': digest, 'source_version': '2'}
        current_ref = {'id': 'current', **binding}
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(tool, arguments, token, **headers):
                return client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream', 'Authorization': 'Bearer ' + token,
                    **headers,
                }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                         'params': {'name': tool, 'arguments': arguments}})

            def result(response):
                self.assertEqual(response.status_code, 200)
                return response.json()['result']

            def success(response):
                reply = result(response)
                self.assertFalse(reply['isError'], reply)
                return reply.get('structuredContent') or json.loads(reply['content'][0]['text'])

            recall = success(call('memory_search_hybrid', {'query': 'Copper Orchid', 'limit': 1}, reader))
            self.assertEqual([(row['id'], row['revision']) for row in recall['results']], [(ident, 2)])
            self.assertFalse(recall['source_provenance']['truncated'])
            self.assertEqual(recall['source_provenance']['edges'], [{'relation': 'evidence_for',
                'record': {'id': ident, 'revision': 2, 'content_sha256': digest},
                'evidence': {'id': 'current', 'revision': 1, 'stale_status': 'current', 'review_status': 'unreviewed'},
            }])
            read = success(call('memory_evidence_read', current_ref, writer))
            self.assertEqual((read['id'], read['source_id'], read['content'], read['source']),
                             ('current', ident, body, source_ref))
            self.assertEqual((read['revision'], read['provenance']['source_hash'],
                              read['provenance']['source_version']), (1, digest, '2'))
            self.assertEqual(call('memory_evidence_read', current_ref, writer,
                                  **{'x-palimpsest-workspace': 'other-workspace'}).status_code, 403)
            for stale_ref in ({**binding, 'id': 'old-revision', 'source_version': '1'},
                              {**binding, 'id': 'old-revision'},
                              {**binding, 'id': 'marked-stale'}):
                with self.subTest(stale_ref=stale_ref):
                    denied = result(call('memory_evidence_read', stale_ref, writer))
                    self.assertIs(denied['isError'], True)
                    self.assertNotIn('Synthetic evidence:', json.dumps(denied))
                    self.assertNotIn(source_ref, json.dumps(denied))

        self.assertEqual(fixture.documents(fixture.destination), expected_authority)
        self.assertEqual(fixture.documents(fixture.evidence_destination), expected_evidence)
        self.assertEqual(fixture.documents(fixture.source), divergent_authority)
        self.assertEqual(fixture.documents(fixture.evidence_source), divergent_evidence)

    def test_restored_review_queue_preserves_approval_and_pending_isolation(self):
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_candidates import OpenSearchCandidateService

        fixture, aggregate = self._auxiliary(OpenSearchAggregate)
        source = OpenSearchCandidateService(aggregate)
        capture = source.capture('snapshot-turn', 'synthetic input', ['Reviewed orchid', 'Pending cedar'],
                                 request_id='snapshot-capture')
        approved, pending = capture['candidates']
        receipt = source.approve(approved['id'], approved['confirmation_sha256'], actor='reviewer',
                                 request_id='snapshot-approval')
        expected = fixture.documents(fixture.source)
        fixture.snapshot()
        source.reject(pending['id'], actor='reviewer', request_id='after-snapshot')
        fixture.restore()
        fixture.assert_distinct_indices()
        restored = OpenSearchCandidateService(OpenSearchAggregate(fixture.destination, 'restore-test', 'synthetic'))
        self.assertEqual(fixture.documents(fixture.destination), expected)
        self.assertEqual(restored.inspect(pending['id'])['status'], 'pending')
        self.assertEqual(source.inspect(pending['id'])['status'], 'rejected')
        self.assertEqual(restored.approve(approved['id'], approved['confirmation_sha256'], actor='reviewer',
                                          request_id='snapshot-approval'), receipt)
        self.assertEqual([row['content'] for row in restored.recall([approved['id'], pending['id']])],
                         ['Reviewed orchid'])
        self.assertEqual(fixture.documents(fixture.destination), expected)

    def test_restored_registry_preserves_rotated_credential_and_workspace_denial(self):
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
        from palimpsest.security import AuthenticationError

        fixture, registry = self._auxiliary(OpenSearchCredentialRegistry)
        admin_receipt = registry.provision('admin', 'synthetic', 'synthetic', 'admin')
        admin = registry.authenticate(admin_receipt['token'], workspace='synthetic')
        original = registry.provision('agent', 'synthetic', 'synthetic')
        rotated = registry.rotate(original['credential_id'], actor=admin)
        old_principal = registry.authenticate(rotated['token'], workspace='synthetic')
        expected = fixture.documents(fixture.source)
        fixture.snapshot()
        self.assertEqual(registry.revoke(rotated['credential_id'], actor=admin),
                         {'credential_id': rotated['credential_id'], 'revoked': True})
        with self.assertRaises(AuthenticationError):
            registry.authenticate(rotated['token'], workspace='synthetic')
        divergent = fixture.documents(fixture.source)
        self.assertNotEqual(divergent, expected)
        fixture.restore()
        fixture.assert_distinct_indices()
        restored = OpenSearchCredentialRegistry(fixture.destination, 'restore-test', 'synthetic')
        self.assertEqual(fixture.documents(fixture.destination), expected)
        self.assertEqual(restored.authenticate(rotated['token'], workspace='synthetic'), old_principal)
        with self.assertRaises(AuthenticationError):
            restored.authenticate(original['token'], workspace='synthetic')
        with self.assertRaises(AuthenticationError):
            restored.authenticate(rotated['token'], workspace='foreign')
        self.assertEqual(fixture.documents(fixture.destination), expected)
        self.assertEqual(fixture.documents(fixture.source), divergent)
        with self.assertRaises(AuthenticationError):
            registry.authenticate(rotated['token'], workspace='synthetic')
        self.assertEqual(len(expected), 2)

    def test_restored_audit_preserves_events_but_rejects_old_index_anchor(self):
        from palimpsest.opensearch_audit import OpenSearchAuditChain
        from tests.test_opensearch_audit_live import LiveOpenSearchAuditTests

        fixture, source = self._auxiliary(OpenSearchAuditChain)
        source.append(LiveOpenSearchAuditTests.event('before-snapshot'))
        private, public = LiveOpenSearchAuditTests.signing_keys()
        original = source.checkpoint(private)
        self.assertTrue(source.verify(original, public)['anchored'])
        expected = source.read()
        fixture.snapshot()
        source.append(LiveOpenSearchAuditTests.event('after-snapshot'))
        fixture.restore()
        fixture.assert_distinct_indices()
        restored = OpenSearchAuditChain(fixture.destination, 'restore-test', 'synthetic')
        self.assertEqual(restored.read(), expected)
        self.assertEqual(len(source.read()), 2)
        self.assertFalse(restored.verify(original, public)['valid'])
        replacement = restored.checkpoint(private)
        self.assertEqual(replacement['payload']['head_hash'], original['payload']['head_hash'])
        self.assertTrue(restored.verify(replacement, public)['anchored'])

    def test_native_snapshot_restores_point_in_time_authority_to_separate_index(self):
        fixture = RestoreFixture(self, _PORT, os.environ.get(
            'PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST', '127.0.0.1'))
        guard = patch('sqlite3.connect', side_effect=AssertionError('no SQLite'))
        guard.start()
        self.addCleanup(guard.stop)
        source = OpenSearchAuthority(fixture.source, Embeddings(), 'restore-test', 'synthetic')
        fixture.initialize(source)

        original = source.remember('Copper Orchid charter', 'fixture:original', t_valid=_START)
        ident = original['id']
        correction = {'t_valid': _EDIT, 'actor': 'synthetic-owner', 'request_id': 'restore-correction'}
        tip = source.correct(ident, 'Steel Otter charter', 'fixture:corrected', 1, **correction)
        forgotten = source.remember('Indigo Orchid forgotten', 'fixture:forgotten', t_valid=_START)['id']
        source.correct(forgotten, 'Indigo Orchid corrected', 'fixture:edit', 1, t_valid=_EDIT)
        source.forget(forgotten, 2)
        expired = source.remember('Amber Orchid expired', 'fixture:expired', t_valid=_START)['id']
        source.set_retention(expired, '2026-02-01T00:00:00Z', expected_revision=1)
        preview = source.retention_preview('2026-03-01T00:00:00Z')
        receipt = source.retention_execute(preview['now'], preview['policy_version'],
                                           preview['preview_hash'], True, 'restore-retention')
        self.assertEqual(receipt['counts']['tombstoned'], 1)

        expected = fixture.documents(fixture.source)
        self.assertEqual(set(expected), {ident, forgotten, expired})
        fixture.snapshot()

        # Restore the earlier state, not a copy of the now-divergent source.
        source.forget(ident, 2)
        later = source.remember('Cobalt Orchid after snapshot', 'fixture:post-snapshot', t_valid=_START)['id']
        divergent = fixture.documents(fixture.source)
        self.assertEqual(set(divergent), {ident, forgotten, expired, later})
        self.assertEqual(divergent[ident]['state'], 'forgotten')
        fixture.restore()
        self.assertEqual(fixture.documents(fixture.source), divergent)
        restored = OpenSearchAuthority(fixture.destination, Embeddings(), 'restore-test', 'synthetic')
        restored.verify()  # No mapping writes or initialization on the destination.
        fixture.assert_distinct_indices()

        actual = fixture.documents(fixture.destination)
        self.assertEqual(actual, expected)
        row = actual[ident]
        for document in actual.values():
            self.assertEqual((document['namespace'], document['workspace']), ('restore-test', 'synthetic'))
        self.assertEqual(row['vector'], [0.0, 1.0])
        self.assertEqual(row['temporal_history'], [
            {'revision': 1, 'valid_from': _START, 'valid_to': _EDIT, 'vector': [1.0, 0.0]},
        ])
        history_keys = ('revision', 'content', 'source', 'category', 'updated_at')
        self.assertEqual(restored.inspect(ident), {
            **tip, 'conflict_status': None, 'conflict_group': None,
            'history': [{key: original[key] for key in history_keys}],
        })
        self.assertEqual(restored.correct(ident, 'Steel Otter charter', 'fixture:corrected', 1, **correction), tip)
        self.assertEqual({key: actual[forgotten][key] for key in ('state', 'revision')},
                         {'state': 'forgotten', 'revision': 3})
        self.assertEqual({key: actual[expired][key] for key in ('state', 'revision')},
                         {'state': 'expired', 'revision': 3})
        tombstone_keys = {'namespace', 'workspace', 'state', 'revision', 'updated_at'}
        self.assertEqual(set(actual[forgotten]), tombstone_keys)
        self.assertEqual(set(actual[expired]), tombstone_keys | {
            'expires_at', 'retention_request_id', 'retention_receipt',
        })
        for tombstone in (forgotten, expired):
            with self.assertRaisesRegex(ValueError, 'memory not available'):
                restored.inspect(tombstone)
        self.assertEqual([item['id'] for item in restored.browse()['results']], [ident])
        for query, point, wanted in (('Steel Otter charter', _EDIT, tip),
                                     ('Copper Orchid charter', _START, original)):
            with self.subTest(query=query):
                rows = restored.search(query, as_of=point)
                self.assertEqual([(r['id'], r['revision'], r['embedding_score']) for r in rows],
                                 [(ident, wanted['revision'], 1.0)])
        for namespace, workspace in (('other-namespace', 'synthetic'), ('restore-test', 'other-workspace')):
            wrong_scope = OpenSearchAuthority(fixture.destination, Embeddings(), namespace, workspace)
            with self.subTest(namespace=namespace, workspace=workspace):
                mismatch = 'schema, model or scope does not match'
                with self.assertRaisesRegex(ValueError, mismatch):
                    wrong_scope.inspect(ident)
                with self.assertRaisesRegex(ValueError, mismatch):
                    wrong_scope.browse()
                with self.assertRaisesRegex(ValueError, mismatch):
                    wrong_scope.search('Steel Otter charter')

        self.assert_mcp_authorization(restored, ident)
        self.assertEqual(fixture.documents(fixture.destination), expected)
        print('Restored exactly 3 documents: 1 active, 1 forgotten, 1 expired; '
              'verified current/historical vectors, scope, history, and MCP authorization.', flush=True)

    def assert_mcp_authorization(self, restored, ident):
        reader, writer, unknown = (secrets.token_urlsafe(32) for _ in range(3))
        app = create_authority_app(restored, AuthorityCredentials(reader, writer, restored.workspace))
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(tool, arguments, token, **headers):
                return client.post('/mcp', headers={
                    'Accept': 'application/json, text/event-stream', 'Authorization': 'Bearer ' + token,
                    **headers,
                }, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                         'params': {'name': tool, 'arguments': arguments}})

            allowed = call('memory_inspect', {'id': ident}, reader)
            self.assertEqual(allowed.status_code, 200)
            result = allowed.json()['result']
            self.assertFalse(result.get('isError'))
            record = result.get('structuredContent') or json.loads(result['content'][0]['text'])
            self.assertEqual(record['id'], ident)
            history = call('memory_correction_history', {'id': ident}, reader).json()['result']
            self.assertFalse(history.get('isError'), history)
            events = history['structuredContent']['events']
            self.assertEqual(len(events), 1)
            self.assertEqual((events[0]['actor'], events[0]['request_id']), ('synthetic-owner', 'restore-correction'))
            self.assertEqual(call('memory_inspect', {'id': ident}, unknown).status_code, 401)
            self.assertEqual(call('memory_inspect', {'id': ident}, reader,
                                  **{'x-palimpsest-workspace': 'other-workspace'}).status_code, 403)
            denied = call('memory_forget', {'id': ident, 'expected_revision': 2}, reader)
            self.assertEqual(denied.status_code, 200)
            result = denied.json()['result']
            self.assertIs(result.get('isError'), True)
            self.assertTrue(result['content'][0]['text'].endswith('write credential required'))
