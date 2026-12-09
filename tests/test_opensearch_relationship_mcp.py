"""In-process contracts for the HTTP authority's opt-in relationship recall."""
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from adapters import palimpsest_mcp_http
from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.opensearch_authority import PREFIX, OpenSearchAuthority
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_authority_relationship import RelationshipAuthorityFixture
from tests.test_opensearch_relationship import NAMESPACE, QUERY, TEXTS, WORKSPACE

_READ = 'r' * 32
_WRITE = 'w' * 32
_TOOL = 'memory_search_hybrid'
_FLAG = '--authority-relationship-recall'
_ORIGIN = 'http://127.0.0.1:15301'
_NOW = '2026-11-01T00:00:00Z'
_START = '2026-01-02T00:00:00Z'


def _client(app):
    return TestClient(app, base_url=_ORIGIN, client=('127.0.0.1', 12345))


def _rpc(client, method, params, token=_READ):
    return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                       'Authorization': 'Bearer ' + token}, json={
        'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})


def _payload(result):
    return result.get('structuredContent') or json.loads(result['content'][0]['text'])


def _tools(client):
    response = _rpc(client, 'tools/list', {})
    response.raise_for_status()
    return {tool['name']: tool for tool in response.json()['result']['tools']}


def _recall(client, query=QUERY, *, token=_READ, **options):
    return _rpc(client, 'tools/call', {'name': _TOOL, 'arguments': {'query': query, **options}}, token)


class _Registry:
    namespace, workspace = NAMESPACE, WORKSPACE

    def authenticate(self, token, workspace=None):
        if workspace != self.workspace or token not in (_READ, _WRITE):
            raise AuthenticationError('unauthorized')
        return Principal('fixture-reader', 'fixture-agent', 'fixture-deployment', self.workspace,
                         'agent' if token == _READ else 'read-write', 'fixture-credential')


class OpenSearchRelationshipMcpTests(unittest.TestCase):
    def test_default_schema_refuses_policy_without_ordinary_recall_fallback(self):
        read, write = 'r' * 32, 'w' * 32
        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, Embeddings(), 'synthetic', 'relationship')
        store.initialize()
        content = 'Atlas owner is Mira'
        memory = store.remember(content, 'evaluation:fixture')
        app = create_authority_app(store, AuthorityCredentials(read, write, store.workspace))
        tool = 'memory_search_hybrid'
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def rpc(method, params):
                response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                       'Authorization': 'Bearer ' + read}, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()['result']

            def recall(**options):
                return rpc('tools/call', {'name': tool, 'arguments': {'query': 'Atlas owner', **options}})

            schema = next(item['inputSchema'] for item in rpc('tools/list', {})['tools'] if item['name'] == tool)
            self.assertEqual(set(schema['properties']), {
                'query', 'limit', 'prefetch', 'as_of', 'overlap_start', 'overlap_end',
                'include_evidence_references',
            })
            self.assertIs(schema['additionalProperties'], False)

            # The same query succeeds without the policy, so fallback would
            # return a real row rather than masking the refusal as abstention.
            ordinary = recall()
            self.assertFalse(ordinary.get('isError'), ordinary)
            ordinary = ordinary.get('structuredContent') or json.loads(ordinary['content'][0]['text'])
            self.assertEqual(ordinary['retrieval_status'], 'supported')
            row, = ordinary['results']
            self.assertEqual((row['id'], row['revision'], row['content']), (memory['id'], 1, content))
            self.assertNotIn('relationship_retrieval', ordinary)

            with patch.object(backend, '_request', wraps=backend._request) as request:
                refused = recall(relationship_policy={'version': 'relationship-v1'})
            request.assert_not_called()
            self.assertIs(refused['isError'], True)
            self.assertNotIn('structuredContent', refused)
            self.assertNotIn(memory['id'], str(refused))
            self.assertNotIn(content, str(refused))


class EnabledRelationshipRecallTests(unittest.TestCase):
    def setUp(self):
        clock = patch('palimpsest.opensearch_authority._now', return_value=_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        self.backend = RelationshipAuthorityFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), NAMESPACE, WORKSPACE)
        self.store.initialize()
        first, middle, last = [self.store.remember(text, 'evaluation:fixture', t_valid=_START) for text in TEXTS]
        middle = self.store.correct(middle['id'], TEXTS[1], 'evaluation:fixture', middle['revision'])
        self.rows = [first, middle, last]
        self.selectors = [{key: row[key] for key in ('id', 'revision')} for row in self.rows]
        self.credentials = OpenSearchAuthorityCredentialAdapter(_Registry())
        self.provenance = Mock(namespace=NAMESPACE, workspace=WORKSPACE)
        self.provenance.recall_graph.return_value = {'fixture': 'ordinary recall'}
        sqlite = patch('sqlite3.connect', side_effect=AssertionError('no SQLite fallback'))
        sqlite.start()
        self.addCleanup(sqlite.stop)

    def app(self, **kwargs):
        return create_authority_app(self.store, self.credentials, provenance_service=self.provenance, **kwargs)

    def test_enabled_without_policy_keeps_ordinary_current_and_temporal_recall(self):
        with _client(self.app()) as off, _client(self.app(enable_relationship_recall=True)) as on:
            off_tools, on_tools = _tools(off), _tools(on)
            self.assertEqual(set(off_tools), set(on_tools))
            before, after = (tools[_TOOL]['inputSchema'] for tools in (off_tools, on_tools))
            self.assertIn('relationship_policy', after['properties'])
            self.assertNotIn('relationship_policy', after.get('required', []))
            self.assertEqual(before, {**after, 'properties': {
                key: value for key, value in after['properties'].items() if key != 'relationship_policy'
            }})
            with patch.object(self.store, '_search_relationship_packet') as packet:
                for options in ({}, {'prefetch': True}, {'as_of': _NOW}, {'overlap_start': _START}):
                    with self.subTest(options=options):
                        result = _recall(on, 'Atlas owner', **options).json()['result']
                        self.assertFalse(result.get('isError'), result)
                        self.assertEqual(result, _recall(off, 'Atlas owner', **options).json()['result'])
                        self.assertNotIn('relationship_retrieval', _payload(result))
                packet.assert_not_called()
            self.assertEqual(self.provenance.recall_graph.call_count, 4)

    def test_native_read_returns_only_packet_rows_and_ordered_exact_selectors(self):
        self.assertEqual(self.selectors[1]['revision'], 2)
        expected_ids = tuple(selector['id'] for selector in self.selectors)
        with (_client(self.app(enable_relationship_recall=True)) as client,
              patch.object(self.store, 'search', side_effect=AssertionError('ordinary recall fallback')) as ordinary,
              patch.object(self.backend, '_request', wraps=self.backend._request) as request):
            result = _recall(client, limit=1, prefetch=True, relationship_policy={}).json()['result']
            self.assertFalse(result.get('isError'), result)
            payload = _payload(result)
        self.assertEqual([ids for _, ids in self.backend.reads], [expected_ids, expected_ids])
        self.assertTrue(request.call_args.args[1].startswith('/_mget?'))
        self.assertEqual(len(self.backend.searches), 1)
        ordinary.assert_not_called()
        self.provenance.recall_graph.assert_not_called()
        self.assertEqual(payload['results'], self.rows[:1])
        self.assertEqual(payload['retrieval_status'], 'supported')
        self.assertIsNone(payload['abstention_reason'])
        self.assertNotIn('source_provenance', payload)
        self.assertEqual(payload['relationship_retrieval'], {
            'version': 'relationship-v1', 'evidence_policy': 'lexical_chain_not_entailment',
            'chains': [self.selectors], 'truncated': True, 'truncation_reasons': ['result_limit'],
        })
        for text in (*TEXTS[1:], 'platform', 'dana'):
            self.assertNotIn(text.casefold(), json.dumps(result).casefold())

    def test_stale_omitted_witness_withholds_chain_rows_and_selectors(self):
        middle = self.backend.documents[self.selectors[1]['id']]

        def stale_on_final_read(read_number):
            if read_number == 2:
                middle['_seq_no'] += 1

        self.backend.before_readback = stale_on_final_read
        with (_client(self.app(enable_relationship_recall=True)) as client,
              patch.object(self.store, 'search', side_effect=AssertionError('ordinary recall fallback')) as ordinary,
              patch.object(self.backend, '_request', wraps=self.backend._request) as request):
            result = _recall(client, limit=1, relationship_policy={}).json()['result']
            self.assertFalse(result.get('isError'), result)
            payload = _payload(result)
        self.assertEqual(len(self.backend.reads), 2)
        self.assertTrue(request.call_args.args[1].startswith('/_mget?'))
        ordinary.assert_not_called()
        self.provenance.recall_graph.assert_not_called()
        self.assertEqual(payload['results'], [])
        self.assertEqual(payload['retrieval_status'], 'insufficient_evidence')
        self.assertEqual(payload['abstention_reason'], 'no_eligible_evidence')
        self.assertEqual(payload['relationship_retrieval']['chains'], [])
        self.assertIs(payload['relationship_retrieval']['truncated'], True)
        self.assertEqual(payload['relationship_retrieval']['truncation_reasons'], ['result_limit', 'witness_revalidation'])
        for value in (*TEXTS, *(selector['id'] for selector in self.selectors), 'mira', 'platform', 'dana'):
            self.assertNotIn(value.casefold(), json.dumps(result).casefold())

    def test_invalid_policies_and_temporal_combinations_refuse_before_authority_io(self):
        with (_client(self.app(enable_relationship_recall=True)) as client,
              patch.object(self.store, 'search', side_effect=AssertionError('ordinary recall fallback')) as ordinary,
              patch.object(self.backend, '_request', side_effect=AssertionError('unexpected authority access')) as request):
            for policy, options in (
                ({}, {'as_of': _NOW}), ({}, {'overlap_start': _START}), ({}, {'overlap_end': _NOW}),
                ({'version': 'relationship-interval-v1'}, {'overlap_start': _START}),
                ({'version': 'relationship-interval-v1'}, {}), ({'version': 'unknown'}, {}),
                ({'unknown': 1}, {}), ({'max_sql_steps': 10}, {}), ({'max_hops': True}, {}),
                ({'max_work': '10'}, {}), ({'max_hops': 4}, {}), ([], {}),
                ('null', {}), ('{}', {}), ({}, {'as_of': 'null'}),
                ({}, {'overlap_start': 'null'}), ({}, {'overlap_end': 'null'}),
                ({}, {'prefetch': 1}), ({}, {'prefetch': 'false'}),
            ):
                with self.subTest(policy=policy, options=options):
                    refused = _rpc(client, 'tools/call', {'name': _TOOL, 'arguments': {
                        'query': QUERY, 'relationship_policy': policy, **options,
                    }}).json()['result']
                    self.assertIs(refused['isError'], True)
                    self.assertNotIn('structuredContent', refused)
            response = _recall(client, token='invalid', relationship_policy={})
            self.assertEqual(response.status_code, 401)
        request.assert_not_called()
        ordinary.assert_not_called()

    def test_packet_failure_is_not_ordinary_recall(self):
        with (_client(self.app(enable_relationship_recall=True)) as client,
              patch.object(self.store, '_search_relationship_packet', side_effect=RuntimeError('fixture')) as packet,
              patch.object(self.store, 'search', side_effect=AssertionError('ordinary recall fallback')) as ordinary):
            refused = _recall(client, limit=20, prefetch=True, relationship_policy={}).json()['result']
            self.assertIs(refused['isError'], True)
            self.assertNotIn('structuredContent', refused)
        packet.assert_called_once_with(QUERY, 8, policy={}, prefetch=True)
        ordinary.assert_not_called()


class RelationshipRecallCliTests(unittest.TestCase):
    def test_flag_registers_policy_on_the_served_app_and_is_default_off(self):
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), NAMESPACE, WORKSPACE)
        store.initialize()
        argv = ['palimpsest-mcp-http', '--storage-backend', 'opensearch']
        for flags in ([], [_FLAG]):
            with (self.subTest(flags=flags), patch.object(sys, 'argv', argv + flags),
                  patch.dict(os.environ, {PREFIX + 'READ_TOKEN': _READ, PREFIX + 'WRITE_TOKEN': _WRITE}, clear=True),
                  patch.object(OpenSearchAuthority, 'from_environment', return_value=store),
                  patch('uvicorn.run') as run, patch('sqlite3.connect', side_effect=AssertionError('no SQLite'))):
                palimpsest_mcp_http.main()
                run.assert_called_once()
                with _client(run.call_args.args[0]) as client:
                    properties = _tools(client)[_TOOL]['inputSchema']['properties']
                    self.assertEqual('relationship_policy' in properties, bool(flags))

    def test_flag_requires_serving_opensearch_before_backend_setup(self):
        with (patch.dict(os.environ, {}, clear=True), patch.object(OpenSearchAuthority, 'from_environment') as setup,
              patch.object(palimpsest_mcp_http.Service, 'open_database') as sqlite):
            for options in ([], ['--storage-backend', 'opensearch', '--initialize-authority']):
                error = io.StringIO()
                with (self.subTest(options=options), patch.object(sys, 'argv', ['palimpsest-mcp-http', _FLAG, *options]),
                      redirect_stderr(error), self.assertRaises(SystemExit) as caught):
                    palimpsest_mcp_http.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(f'{_FLAG} requires serving OpenSearch MCP HTTP', error.getvalue())
        setup.assert_not_called()
        sqlite.assert_not_called()


class TypoRecallCliTests(unittest.TestCase):
    flag = '--authority-typo-recall'

    def test_flag_passes_explicit_opt_in_to_served_authority_factory(self):
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), NAMESPACE, WORKSPACE)
        store.initialize()
        argv = ['palimpsest-mcp-http', '--storage-backend', 'opensearch']
        for flags in ([], [self.flag]):
            with (self.subTest(flags=flags), patch.object(sys, 'argv', argv + flags),
                  patch.dict(os.environ, {PREFIX + 'READ_TOKEN': _READ, PREFIX + 'WRITE_TOKEN': _WRITE}, clear=True),
                  patch.object(OpenSearchAuthority, 'from_environment', return_value=store),
                  patch('uvicorn.run') as run, patch('sqlite3.connect', side_effect=AssertionError('no SQLite'))):
                palimpsest_mcp_http.main()
                run.assert_called_once()
                with _client(run.call_args.args[0]) as client:
                    properties = _tools(client)[_TOOL]['inputSchema']['properties']
                    self.assertEqual('typo_policy' in properties, bool(flags))

    def test_flag_refuses_sqlite_and_offline_actions_before_storage_setup(self):
        authority = ['--storage-backend', 'opensearch']
        document = ['--authority-document-config', 'synthetic-documents.json']
        routes = ([], [*authority, '--initialize-authority'], [*authority, '--bootstrap-admin'],
                  [*authority, *document, '--sync-authority-source', 'source'],
                  [*authority, *document, '--read-authority-sync-history', 'source'],
                  [*authority, *document, '--read-authority-sync-status', 'source'])
        with (patch.dict(os.environ, {}, clear=True), patch.object(OpenSearchAuthority, 'from_environment') as setup,
              patch.object(palimpsest_mcp_http.Service, 'open_database') as sqlite):
            for options in routes:
                error = io.StringIO()
                with (self.subTest(options=options), patch.object(sys, 'argv', ['palimpsest-mcp-http', self.flag, *options]),
                      redirect_stderr(error), self.assertRaises(SystemExit) as caught):
                    palimpsest_mcp_http.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(f'{self.flag} requires serving OpenSearch MCP HTTP', error.getvalue())
        setup.assert_not_called()
        sqlite.assert_not_called()
