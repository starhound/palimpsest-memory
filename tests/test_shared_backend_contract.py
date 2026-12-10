"""Behavioral contract for the two authenticated MCP memory backends.

Set PALIMPSEST_TEST_OPENSEARCH_PORT=19273 to opt in. Set
PALIMPSEST_REQUIRE_LIVE_OPENSEARCH=1 in a required live run: missing or
incorrect port, unavailable node, and wrong cluster identity are failures.

The APIs differ: SQLite uses successor IDs and revalidates memory provenance;
OpenSearch uses CAS revisions and revalidates separate, source-bound evidence.
This suite compares observable guarantees, not ranks, receipt formats, or an
imagined common evidence API. It uses no remote embedding provider.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from starlette.testclient import TestClient

from adapters import palimpsest_mcp, palimpsest_mcp_http
from palimpsest.native_search_backends import NativeOpenSearchVectorStore, _NoRedirect
from palimpsest.opensearch_authority import PREFIX, OpenSearchAuthority
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings

PORT_VAR = 'PALIMPSEST_TEST_OPENSEARCH_PORT'
REQUIRED_VAR = 'PALIMPSEST_REQUIRE_LIVE_OPENSEARCH'
ORIGIN = 'http://127.0.0.1:19273'
CLUSTER = 'palimpsest-authority-contract-test'
NAMESPACE, WORKSPACE = 'synthetic-contract', 'shared-backends'
READER = 'synthetic-shared-contract-reader-token'
WRITER = 'synthetic-shared-contract-writer-token'
START, EDIT = '2025-01-01T00:00:00Z', '2025-02-01T00:00:00Z'
QUERY = 'Copper Orchid'
ORIGINAL = 'Copper Orchid status is pending'
CORRECTED = 'Copper Orchid status is confirmed'
SOURCE = 'synthetic://orchid'


class SharedBehavior:
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        scratch = Path(__file__).resolve().parent.parent
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=scratch)))
        self.stack.enter_context(patch.dict(os.environ, {
            'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.home),
            'XDG_DATA_HOME': str(self.home), 'XDG_CACHE_HOME': str(self.home),
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic', 'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'LANGFUSE_ENABLED': '0', 'PALIMPSEST_LANGFUSE_ENABLED': '0',
        }, clear=True))
        self.open_backend()
        self.reader = self.registry.provision('reader', 'synthetic', WORKSPACE, 'agent', token=READER)
        self.writer = self.registry.provision('writer', 'synthetic', WORKSPACE, 'admin', token=WRITER)
        self.client = self.stack.enter_context(TestClient(
            self.app(), base_url='http://127.0.0.1:15300', client=('127.0.0.1', 12345),
        ))

    def rpc(self, method, params, *, token=WRITER, **extra_headers):
        headers = {'Accept': 'application/json, text/event-stream', **extra_headers}
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        return self.client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
        })

    def tool_result(self, name, args, *, token=WRITER):
        response = self.rpc('tools/call', {'name': 'memory_' + name, 'arguments': args}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['result']

    def call(self, name, args, *, token=WRITER):
        result = self.tool_result(name, args, token=token)
        self.assertFalse(result.get('isError', False), result)
        return self.payload(result)

    @staticmethod
    def payload(result):
        if 'structuredContent' in result:
            return result['structuredContent']
        return json.loads(result['content'][0]['text'])

    def refused(self, name, args, *, token=WRITER, reason=None):
        result = self.tool_result(name, args, token=token)
        self.assertIs(result.get('isError'), True, result)
        self.assertNotIn('structuredContent', result)
        if reason:
            self.assertRegex(result['content'][0]['text'], reason)
        self.assertNotIn(ORIGINAL, str(result))

    def inventory(self):
        response = self.rpc('tools/list', {})
        self.assertEqual(response.status_code, 200, response.text)
        return {tool['name']: tool['inputSchema']['properties']
                for tool in response.json()['result']['tools']}

    def remember(self):
        args = dict(content=ORIGINAL, source=SOURCE, t_valid=START, request_id='remember-orchid')
        row = self.call('remember', args)
        self.assertEqual(self.call('remember', args)['id'], row['id'])
        self.refused('remember', dict(args, content=CORRECTED))
        self.assertEqual(self.call('inspect', {'id': row['id']})['content'], ORIGINAL)
        self.prepare_recall(row)
        return row

    def recall(self, *, token=WRITER, **window):
        result = self.call('search_hybrid', {'query': QUERY, **window}, token=token)
        return [(row['id'], row['content'], row['source']) for row in result['results']]

    def correction_args(self, row, content=CORRECTED):
        return {'id': row['id'], 'content': content, 'source': SOURCE, 't_valid': EDIT,
                **self.revision_arg(row)}

    def test_credentials_deny_mutation_scope_spoof_and_post_revocation_read(self):
        row = self.remember()
        params = {'name': 'memory_inspect', 'arguments': {'id': row['id']}}
        for token in (None, 'synthetic-invalid-token'):
            with self.subTest(token=token):
                response = self.rpc('tools/call', params, token=token)
                self.assertEqual(response.status_code, 401)
                self.assertNotIn(ORIGINAL, response.text)
        self.assertEqual(self.rpc('tools/call', params, token=READER,
                                  **{'X-Palimpsest-Workspace': 'other'}).status_code, 403)
        self.assertEqual(self.call('inspect', {'id': row['id']}, token=READER)['content'], ORIGINAL)
        self.refused('correct', self.correction_args(row), token=READER,
                     reason='insufficient role|write credential required')
        self.assertEqual(self.recall(token=READER), [(row['id'], ORIGINAL, SOURCE)])
        admin = self.registry.authenticate(WRITER, WORKSPACE)
        self.assertTrue(self.registry.revoke(self.reader['credential_id'], actor=admin)['revoked'])
        response = self.rpc('tools/call', params, token=READER)
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(ORIGINAL, response.text)
        self.assertEqual(self.recall(), [(row['id'], ORIGINAL, SOURCE)])

    def test_correction_replaces_current_recall_and_forget_withdraws_history(self):
        original = self.remember()
        self.assertEqual(self.recall(), [(original['id'], ORIGINAL, SOURCE)])
        args = self.correction_args(original)
        corrected = self.call('correct', args)
        self.refused('correct', dict(args, content='Copper Orchid stale replacement'),
                     reason='active leaf|revision conflict')
        self.assertEqual(self.call('inspect', {'id': corrected['id']})['content'], CORRECTED)
        self.assertEqual(self.recall(), [(corrected['id'], CORRECTED, SOURCE)])
        self.assertEqual(self.recall(as_of='2025-01-31T23:59:59.999999Z'),
                         [(original['id'], ORIGINAL, SOURCE)])
        self.assertEqual(self.recall(as_of=EDIT), [(corrected['id'], CORRECTED, SOURCE)])
        self.call('forget', {'id': corrected['id'], **self.revision_arg(corrected)})
        self.assertEqual(self.recall(), [])
        self.assertEqual(self.recall(as_of=START), [])
        self.assert_forgotten_inspection(corrected)

    def test_competing_corrections_allow_at_most_one_successor(self):
        row = self.remember()
        start = Barrier(2)

        def correct(content):
            start.wait(timeout=10)
            return self.tool_result('correct', self.correction_args(row, content))

        contenders = ('Copper Orchid outcome amber', 'Copper Orchid outcome jade')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(correct, contenders))
        winners = [self.payload(result) for result in results if not result.get('isError', False)]
        losers = [result for result in results if result.get('isError')]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(len(losers), 1, results)
        self.assertRegex(losers[0]['content'][0]['text'], 'active leaf|revision conflict')
        winner = winners[0]
        self.assertIn(winner['content'], contenders)
        self.assertEqual(self.recall(), [(winner['id'], winner['content'], SOURCE)])
        self.assertEqual(self.recall(as_of=START), [(row['id'], ORIGINAL, SOURCE)])

    def test_same_instant_multihop_lineage_boundaries_and_receipts(self):
        original = self.remember()
        first_source, final_source = 'synthetic://orchid/confirmed', 'synthetic://orchid/archived'
        first_args = {**self.correction_args(original), 'source': first_source, 'request_id': 'orchid-edit-1'}
        middle = self.call('correct', first_args)
        self.assertEqual(self.call('correct', first_args), middle)
        self.assertEqual(self.recall(as_of=EDIT, token=READER), [(middle['id'], CORRECTED, first_source)])
        final_content = 'Copper Orchid status is archived'
        offset_edit = '2025-01-31T19:00:00-05:00'
        second_args = {**self.correction_args(middle, final_content), 'source': final_source,
                       't_valid': offset_edit, 'request_id': 'orchid-edit-2'}
        final = self.call('correct', second_args)
        self.assertEqual(self.call('correct', second_args), final)
        self.refused('correct', dict(second_args, content='Copper Orchid conflicting replay'),
                     reason='idempotency key conflict|revision conflict')
        self.assert_revision_lineage(original, middle, final)

        history_args = {'id': final['id']}
        history = self.call('correction_history', history_args, token=READER)
        self.assertEqual(history['scope'], {'namespace': NAMESPACE, 'workspace': WORKSPACE})
        self.assertEqual((history['fact_id'], history['chain_root']), (final['id'], original['id']))
        self.assertEqual((history['event_count'], history['truncated']), (2, False))
        events = history['events']
        self.assertEqual(len({event['event_id'] for event in events}), 2)
        for event, before, after, args in zip(events, (original, middle), (middle, final),
                                              (first_args, second_args), strict=True):
            self.assertEqual(event['request_id'], args['request_id'])
            self.assertEqual(event['actor'], self.correction_actor())
            self.assertEqual(datetime.fromisoformat(event['effective_at']), datetime.fromisoformat(EDIT))
            self.assertEqual(event['old_content_sha256'], sha256(before['content'].encode()).hexdigest())
            self.assertEqual(event['new_content_sha256'], sha256(after['content'].encode()).hexdigest())
            self.assertEqual((event['old_source'], event['source_ref']), (before['source'], args['source']))
            self.assertEqual(event['field_diff']['status'], 'available')
        self.assert_event_identity(events, original, middle, final)
        bounded = self.call('correction_history', {**history_args, 'limit': 1}, token=READER)
        self.assertEqual((bounded['event_count'], bounded['truncated']), (2, True))
        self.assertEqual(bounded['events'], events[:1])

        before = (original['id'], ORIGINAL, SOURCE)
        after = (final['id'], final_content, final_source)
        for window, expected in (
            ({'as_of': '2025-01-31T23:59:59.999999Z'}, [before]),
            ({'as_of': EDIT}, [after]),
            ({'overlap_end': EDIT}, [before]),
            ({'overlap_start': EDIT}, [after]),
            ({'overlap_start': START, 'overlap_end': '2025-03-01T00:00:00Z'}, [before, after]),
        ):
            with self.subTest(window=window):
                self.assertCountEqual(self.recall(token=READER, **window), expected)
        self.assertEqual(self.recall(token=READER), [after])
        self.call('forget', {'id': final['id'], **self.revision_arg(final)})
        for window in ({}, {'overlap_start': START}, {'as_of': START}, {'as_of': EDIT}):
            with self.subTest(forgotten_window=window):
                self.assertEqual(self.recall(token=READER, **window), [])
        self.assert_forgotten_correction_history(history_args, events)

    def test_provenance_revalidation_replays_and_suppresses_stale_evidence(self):
        source = self.remember()
        evidence = self.bind_evidence(source)
        self.assertEqual(self.eligible_evidence_ids(), [evidence])
        first = self.revalidate(evidence, source, 'check-current')
        self.assertEqual(first['outcome'], 'revalidated')
        self.assertIs(first['eligible'], True)
        self.assertEqual(self.revalidate(evidence, source, 'check-current'), first)
        current = self.change_source(source)
        stale = self.revalidate(evidence, current, 'check-changed')
        self.assertEqual(stale['outcome'], 'superseded')
        self.assertIs(stale['eligible'], False)
        self.assertIs(stale['stale_suppressed'], True)
        self.assertEqual(self.revalidate(evidence, current, 'check-changed'), stale)
        self.assertEqual(self.eligible_evidence_ids(), [])


class SQLiteSharedBackendTests(SharedBehavior, unittest.TestCase):
    def correction_actor(self):
        return 'writer:synthetic'

    def assert_revision_lineage(self, original, middle, final):
        self.assertEqual(len({original['id'], middle['id'], final['id']}), 3)
        inspected = self.call('inspect', {'id': final['id']}, token=READER)
        history = inspected['history']
        self.assertEqual([(r['id'], r['content'], r['status']) for r in history], [
            (original['id'], original['content'], 'superseded'),
            (middle['id'], middle['content'], 'superseded'),
            (final['id'], final['content'], 'active'),
        ])
        self.assertEqual(datetime.fromisoformat(history[1]['t_valid']),
                         datetime.fromisoformat(history[1]['t_invalid']))

    def assert_event_identity(self, events, original, middle, final):
        self.assertEqual([(e['old_fact_id'], e['new_fact_id']) for e in events],
                         [(original['id'], middle['id']), (middle['id'], final['id'])])
        self.assertEqual([e['event_id'] for e in events],
                         [middle['correction_event_id'], final['correction_event_id']])

    def assert_forgotten_correction_history(self, args, events):
        # SQLite retains the event metadata, but no longer exposes the diff.
        forgotten = self.call('correction_history', args, token=READER)
        self.assertEqual(forgotten['event_count'], 2)
        self.assertEqual([e['event_id'] for e in forgotten['events']], [e['event_id'] for e in events])
        self.assertEqual([(e['field_diff']['status'], e['field_diff']['fields']) for e in forgotten['events']],
                         [('unavailable', {}), ('unavailable', {})])

    def open_backend(self):
        self.store = Store(self.home / 'memory.sqlite3', namespace=NAMESPACE, workspace=WORKSPACE)
        self.registry = self.service().security

    def service(self):
        return Service(self.store, require_principal=True)

    def app(self):
        self.stack.enter_context(patch.object(palimpsest_mcp, '_service', None))
        self.stack.enter_context(patch.object(palimpsest_mcp.mcp, '_session_manager', None))
        for flag in ('stateless_http', 'json_response'):
            self.stack.enter_context(patch.object(palimpsest_mcp.mcp.settings, flag, False))
        return palimpsest_mcp_http.create_app(self.service())

    def prepare_recall(self, row):
        repaired = self.call('provenance_repair', {
            'id': row['id'], 'user_confirmed': True, 'source_ref': SOURCE,
            'source_hash': self.content_hash(row), 'source_version': '1',
        })
        self.assertIs(repaired['repair_applied'], True)
        self.assertEqual(repaired['classification'], 'verified')

    @staticmethod
    def content_hash(row):
        return sha256(row['content'].encode()).hexdigest()

    def revision_arg(self, row):
        return {}

    def assert_forgotten_inspection(self, row):
        # SQLite retains deleted lineage for direct inspection, not for recall.
        inspected = self.call('inspect', {'id': row['id']})
        self.assertEqual(inspected['status'], 'deleted')
        self.assertEqual([item['status'] for item in inspected['history']], ['deleted', 'deleted'])

    def bind_evidence(self, source):
        return source['id']

    def change_source(self, source):
        # SQLite accepts an observed fingerprint (no separate authority binding).
        return {'content': CORRECTED}

    def revalidate(self, evidence, source, request_id):
        return self.call('stale_revalidate', {
            'id': evidence, 'source_hash': self.content_hash(source), 'request_id': request_id,
        })

    def eligible_evidence_ids(self):
        return [ident for ident, _, _ in self.recall()]

    def test_sqlite_does_not_offer_authority_bound_evidence_tools(self):
        tools = self.inventory()
        self.assertIn('memory_stale_revalidate', tools)
        self.assertNotIn('source_version', tools['memory_evidence_append'])
        self.assertNotIn('memory_evidence_read', tools)
        self.assertNotIn('memory_evidence_revalidate', tools)


class OpenSearchSharedBackendTests(SharedBehavior, unittest.TestCase):
    def correction_actor(self):
        return self.writer['principal_id']

    def assert_revision_lineage(self, original, middle, final):
        self.assertEqual(original['id'], middle['id'])
        self.assertEqual(middle['id'], final['id'])
        inspected = self.call('inspect', {'id': final['id']}, token=READER)
        self.assertEqual([(r['revision'], r['content']) for r in [*inspected['history'], inspected]],
                         [(1, original['content']), (2, middle['content']), (3, final['content'])])
        self.assertEqual([original['revision'], middle['revision'], final['revision']], [1, 2, 3])

    def assert_event_identity(self, events, original, middle, final):
        # The public events use one stable fact ID; inspect exposes the revisions.
        self.assertEqual([(e['old_fact_id'], e['new_fact_id'], e['created_at']) for e in events], [
            (original['id'], middle['id'], middle['updated_at']),
            (middle['id'], final['id'], final['updated_at']),
        ])

    def assert_forgotten_correction_history(self, args, events):
        self.refused('correction_history', args, token=READER, reason='memory unavailable')

    def setUp(self):
        port = os.environ.get(PORT_VAR)
        required = os.environ.get(REQUIRED_VAR)
        if required not in (None, '0', '1'):
            self.fail(f'{REQUIRED_VAR} must be 0 or 1 when set')
        if port is None and required != '1':
            self.skipTest(f'live backend not selected; set {PORT_VAR}=19273')
        self.assertEqual(port, '19273', f'live backend requires {PORT_VAR}=19273 exactly')
        super().setUp()

    def verify_cluster(self, backend):
        try:
            root = backend._request('GET', '/', root=True)
        except RuntimeError as exc:
            self.fail(f'required disposable OpenSearch unreachable at {ORIGIN}: {exc}')
        self.assertEqual(root.get('cluster_name'), CLUSTER)
        self.assertEqual(root.get('version', {}).get('distribution'), 'opensearch')
        return root['cluster_uuid']

    def delete_index(self, backend):
        self.assertEqual(self.verify_cluster(backend), self.cluster_uuid)
        backend._request('DELETE', '', allow_not_found=True)
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

    def cli(self, *args):
        argv = ['palimpsest-mcp-http', '--storage-backend', 'opensearch',
                '--namespace', NAMESPACE, '--workspace', WORKSPACE,
                '--authority-evidence-index', self.evidence_backend.index,
                '--credential-registry-index', self.registry_backend.index, *args]
        with patch.object(sys, 'argv', argv), patch(
            'palimpsest.opensearch_authority.RemoteGPUEmbeddingProvider.from_environment',
            return_value=Embeddings(),
        ):
            return palimpsest_mcp_http.main()

    def open_backend(self):
        self.stack.enter_context(patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')))
        # Connect directly, without proxy or redirect, even if the runner has
        # previously populated urllib's global opener. All storage is real HTTP.
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        self.stack.enter_context(patch('palimpsest.native_search_backends.urlopen', opener.open))
        prefix = 'palimpsest-shared-contract-' + uuid4().hex
        self.backend = NativeOpenSearchVectorStore(ORIGIN, prefix, 2, auth_mode='none')
        self.evidence_backend = NativeOpenSearchVectorStore(ORIGIN, prefix + '-evidence', 2, auth_mode='none')
        self.registry_backend = NativeOpenSearchVectorStore(ORIGIN, prefix + '-credentials', 2, auth_mode='none')
        self.cluster_uuid = self.verify_cluster(self.backend)
        for backend in (self.backend, self.evidence_backend, self.registry_backend):
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
            self.stack.callback(self.delete_index, backend)
        os.environ.update({
            PREFIX + 'URL': ORIGIN, PREFIX + 'INDEX': prefix, PREFIX + 'DIMENSION': '2',
            PREFIX + 'AUTH_MODE': 'none', 'REMOTE_GPU_EMBEDDING_URL': ORIGIN + '/unused-fixture',
            'REMOTE_GPU_EMBEDDING_MODEL': Embeddings.model_id,
        })
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(self.cli('--initialize-authority'), 0)
        self.assertEqual(output.getvalue().strip(), 'OpenSearch authority index verified')
        for backend in (self.backend, self.evidence_backend, self.registry_backend):
            result = backend._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
            self.assertIs(result['acknowledged'], True)
            settings = backend._request('GET', '/_settings')[backend.index]['settings']['index']
            self.assertEqual(settings['number_of_replicas'], '0')
        self.registry = OpenSearchCredentialRegistry(self.registry_backend, NAMESPACE, WORKSPACE)

    def app(self):
        # Replace only the socket bind: startup, authorization, routing and
        # native storage all execute the production paths.
        with patch('uvicorn.run') as run:
            self.cli()
        run.assert_called_once()
        return run.call_args.args[0]

    def prepare_recall(self, row):
        pass  # Native authority binds the initial revision on remember.

    def revision_arg(self, row):
        return {'expected_revision': row['revision']}

    def assert_forgotten_inspection(self, row):
        self.refused('inspect', {'id': row['id']}, reason='memory unavailable')

    @staticmethod
    def binding(row):
        return {'source_id': row['id'], 'source_hash': sha256(row['content'].encode()).hexdigest(),
                'source_version': str(row['revision'])}

    def bind_evidence(self, source):
        evidence = self.call('evidence_append', {
            'id': 'orchid-evidence', 'content': 'synthetic evidence body', 'source': SOURCE,
            'request_id': 'append-evidence', **self.binding(source),
        })
        return evidence['id']

    def change_source(self, source):
        return self.call('correct', self.correction_args(source))

    def revalidate(self, evidence, source, request_id):
        return self.call('evidence_revalidate', {
            'id': evidence, 'request_id': request_id, **self.binding(source),
        })

    def eligible_evidence_ids(self):
        page = self.call('evidence_list', {}, token=READER)
        self.assertIs(page['content_included'], False)
        self.assertNotIn('synthetic evidence body', str(page))
        return [row['id'] for row in page['results']]

    def test_authority_does_not_offer_sqlite_in_place_memory_provenance(self):
        tools = self.inventory()
        self.assertNotIn('memory_provenance_repair', tools)
        self.assertNotIn('memory_stale_revalidate', tools)
        self.assertIn('source_version', tools['memory_evidence_revalidate'])

    def test_evidence_read_withholds_payload_when_source_changes_mid_request(self):
        original = self.remember()
        evidence = self.bind_evidence(original)
        args = {'id': evidence, **self.binding(original)}
        self.assertEqual(self.call('evidence_read', args)['content'], 'synthetic evidence body')
        self.refused('evidence_read', args, token=READER, reason='write credential required')
        authority = OpenSearchAuthority(self.backend, Embeddings(), NAMESPACE, WORKSPACE)
        read = OpenSearchProvenanceService.read
        changes = []

        def read_then_correct(service, evidence_id, **kwargs):
            row = read(service, evidence_id, **kwargs)
            self.assertEqual(row['content'], 'synthetic evidence body')
            self.assertEqual(kwargs['authoritative_source'], self.binding(original))
            changes.append(authority.correct(original['id'], CORRECTED, SOURCE, original['revision'], t_valid=EDIT))
            return row

        with patch.object(OpenSearchProvenanceService, 'read', read_then_correct):
            result = self.tool_result('evidence_read', args)
        self.assertEqual(len(changes), 1)
        self.assertIs(result.get('isError'), True, result)
        self.assertRegex(result['content'][0]['text'], 'authority unavailable|outcome unconfirmed')
        self.assertNotIn('synthetic evidence body', str(result))
        self.assertNotIn('structuredContent', result)
        self.assertEqual(self.call('inspect', {'id': original['id']})['content'], CORRECTED)
        self.refused('evidence_read', args, reason='memory unavailable')
        self.assertEqual(self.eligible_evidence_ids(), [])

    def test_deleted_authority_index_fails_closed_without_sqlite(self):
        row = self.remember()
        self.assertEqual(self.recall(), [(row['id'], ORIGINAL, SOURCE)])
        self.delete_index(self.backend)
        self.refused('search_hybrid', {'query': QUERY}, reason='authority unavailable')
        self.refused('remember', {'content': CORRECTED, 'source': SOURCE}, reason='authority unavailable')
        self.assertEqual(self.backend._request('GET', '', allow_not_found=True)['status'], 404)
