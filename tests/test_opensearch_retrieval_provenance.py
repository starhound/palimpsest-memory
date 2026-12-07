import copy
import hashlib
import json
import os
import unittest
import uuid
from contextlib import ExitStack
from typing import Any
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_provenance import SearchFixture


class RetrievalEvidenceFixture(SearchFixture):
    def _request(self, method, path, body=None, **kwargs):
        if method == 'POST' and path == '/_search?allow_partial_search_results=false':
            response: Any = super()._request(method, '/_search', body, **kwargs)
            for hit in response['hits']['hits']:
                src = hit['_source']
                hit['_source'] = {k: src[k] for k in ('resource_id', 'namespace', 'workspace')}
                hit['_source']['payload'] = {'source_id': src['payload'].get('source_id')}
            return {**response, 'timed_out': False, '_shards': {'failed': 0}}
        if method == 'POST' and path == '/_mget?realtime=true':
            assert body is not None
            return {'docs': [copy.deepcopy(self.docs.get(ident, {'_id': ident, '_index': self.index, 'found': False}))
                             for ident in body['ids']]}
        return super()._request(method, path, body, **kwargs)


class RetrievalContract(unittest.TestCase):
    def initialize(self, authority_backend, evidence_backend):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch('sqlite3.connect', side_effect=AssertionError('SQLite forbidden')))
        self.authority = OpenSearchAuthority(authority_backend, Embeddings(), 'synthetic', 'workspace')
        self.authority.initialize()
        self.provenance = OpenSearchProvenanceService(evidence_backend, 'synthetic', 'workspace')
        self.provenance.initialize()
        self.row = self.authority.remember('Copper Orchid is a synthetic project.', 'fixture')
        self.reader, self.writer = 'reader-' + 'r' * 32, 'writer-' + 'w' * 32
        credentials = AuthorityCredentials(self.reader, self.writer, 'workspace')
        app = create_authority_app(self.authority, credentials, provenance_service=self.provenance)
        self.client = stack.enter_context(TestClient(app, base_url='http://127.0.0.1:15302',
                                                    client=('127.0.0.1', 12345)))

    def append(self, ident, *, row=None, source_hash=None, source_version=None):
        row = self.row if row is None else row
        return self.provenance.append(ident, content='private evidence body', source='private://locator',
            source_id=row['id'], provenance={'source_hash': source_hash or self.source_hash(row),
                'source_version': source_version or str(row['revision']), 'review_status': 'approved'}, request_id=ident)

    @staticmethod
    def source_hash(row):
        return hashlib.sha256(row['content'].encode()).hexdigest()

    def call(self, name, arguments, *, writer=False):
        return self.client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
            'Authorization': 'Bearer ' + (self.writer if writer else self.reader)},
            json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                  'params': {'name': name, 'arguments': arguments}}).json()['result']

    def search(self, **kwargs):
        result = self.call('memory_search_hybrid', {'query': 'Copper Orchid', **kwargs})
        self.assertFalse(result['isError'], result)
        return result.get('structuredContent') or json.loads(result['content'][0]['text'])

    def edge_ids(self, response):
        return [edge['evidence']['id'] for edge in response['source_provenance']['edges']]

    def check_current_exact_lifecycle_and_no_auto_trust(self):
        binding = {'source_id': self.row['id'], 'source_hash': self.source_hash(self.row), 'source_version': '1'}
        result = self.call('memory_evidence_append', {'id': 'exact', 'content': 'private evidence body',
            'source': 'private://locator', 'request_id': 'exact', 'provenance_data': {'review_status': 'approved'},
            **binding}, writer=True)
        self.assertFalse(result['isError'], result)
        self.append('wrong-revision', source_version='2')
        self.append('wrong-hash', source_hash='0' * 64)
        unrelated = self.authority.remember('Synthetic unrelated recipe.', 'fixture')
        self.append('different-record', row=unrelated)
        response = self.search(limit=1)
        self.assertEqual(response['results'][0]['id'], self.row['id'])
        self.assertEqual(response['retrieval_status'], 'supported')
        self.assertEqual(self.edge_ids(response), ['exact'])
        graph = response['source_provenance']
        self.assertFalse(graph['truncated'])
        self.assertEqual(graph['edges'], [{'relation': 'evidence_for',
            'record': {'id': self.row['id'], 'revision': 1, 'content_sha256': binding['source_hash']},
            'evidence': {'id': 'exact', 'revision': 1, 'stale_status': 'current', 'review_status': 'unreviewed'}}])
        for private in ('private evidence body', 'private://locator', 'approved', 'wrong-hash', 'different-record'):
            self.assertNotIn(private, repr(graph))
        self.provenance.stale_revalidate('exact', source_hash='0' * 64, request_id='drift')
        stale = self.search()
        self.assertEqual(self.edge_ids(stale), [])
        self.assertEqual(stale['results'], response['results'])
        self.assertEqual(stale['retrieval_status'], response['retrieval_status'])
        result = self.call('memory_evidence_revalidate', {'id': 'exact', 'request_id': 'restore', **binding}, writer=True)
        self.assertFalse(result['isError'], result)
        self.assertEqual(self.search(prefetch=True)['source_provenance']['edges'][0]['evidence'],
                         {'id': 'exact', 'revision': 3, 'stale_status': 'revalidated', 'review_status': 'unreviewed'})
        self.provenance.close('exact', request_id='close')
        self.assertEqual(self.edge_ids(self.search()), [])

    def check_same_content_correction_and_forgotten_record_do_not_inherit_evidence(self):
        self.append('old')
        corrected = self.authority.correct(self.row['id'], self.row['content'], 'corrected', 1)
        self.append('new', row=corrected)
        response = self.search()
        self.assertEqual(response['results'][0]['revision'], 2)
        self.assertEqual(self.edge_ids(response), ['new'])
        self.authority.forget(self.row['id'], 2)
        gone = self.search()
        self.assertEqual(gone['results'], [])
        self.assertEqual(self.edge_ids(gone), [])
        self.assertEqual(gone['retrieval_status'], 'insufficient_evidence')


class SyntheticRetrievalTests(RetrievalContract):
    def setUp(self):
        self.initialize(OpenSearchFixture(), RetrievalEvidenceFixture())

    test_current_exact_lifecycle_and_no_auto_trust = RetrievalContract.check_current_exact_lifecycle_and_no_auto_trust
    test_same_content_correction = RetrievalContract.check_same_content_correction_and_forgotten_record_do_not_inherit_evidence

    def test_realtime_evidence_lifecycle_overrides_stale_search_view(self):
        self.append('exact')
        handle = self.provenance.backend._request
        snapshots = []

        def request(method, path, body=None, **kwargs):
            if path.startswith('/_search'):
                if not snapshots:
                    snapshots.append(handle(method, path, body, **kwargs))
                return snapshots[0]
            return handle(method, path, body, **kwargs)

        with patch.object(self.provenance.backend, '_request', side_effect=request):
            self.assertEqual(self.edge_ids(self.search()), ['exact'])
            self.provenance.close('exact', request_id='close')
            self.assertEqual(self.edge_ids(self.search()), [])

    def test_source_corrected_during_evidence_lookup_withholds_edge(self):
        self.append('exact')
        handle = self.provenance.backend._request

        def request(method, path, body=None, **kwargs):
            if path.startswith('/_search'):
                self.authority.correct(self.row['id'], self.row['content'], 'new source', 1)
            return handle(method, path, body, **kwargs)

        with patch.object(self.provenance.backend, '_request', side_effect=request):
            self.assertEqual(self.edge_ids(self.search()), [])

    def test_expiry_during_evidence_lookup_withholds_edge(self):
        expiry = '2026-01-02T00:00:00Z'
        handle = self.provenance.backend._request
        with patch('palimpsest.opensearch_authority._now', return_value='2026-01-01T00:00:00Z') as clock:
            self.authority.set_retention(self.row['id'], expiry, expected_revision=1)
            self.append('exact', row=self.authority.inspect(self.row['id']))
            self.assertEqual(self.edge_ids(self.search()), ['exact'])

            def request(method, path, body=None, **kwargs):
                if path.startswith('/_search'):
                    clock.return_value = expiry
                return handle(method, path, body, **kwargs)

            with patch.object(self.provenance.backend, '_request', side_effect=request):
                self.assertEqual(self.edge_ids(self.search()), [])
            self.assertEqual(self.search()['results'], [])

    def test_corrupt_or_incomplete_evidence_backend_fails_closed(self):
        self.append('exact')
        handle = self.provenance.backend._request
        for flaw in ('partial search', 'foreign scope', 'wrong document', 'tampered body'):
            with self.subTest(flaw=flaw):
                def request(method, path, body=None, *, flaw=flaw, **kwargs):
                    reply = handle(method, path, body, **kwargs)
                    if path.startswith('/_search'):
                        if flaw == 'partial search':
                            reply['_shards']['failed'] = 1
                        elif flaw == 'foreign scope':
                            reply['hits']['hits'][0]['_source']['workspace'] = 'foreign'
                    elif path.startswith('/_mget'):
                        if flaw == 'wrong document':
                            reply['docs'][0]['_id'] = 'not-the-requested-evidence'
                        elif flaw == 'tampered body':
                            reply['docs'][0]['_source']['payload']['content'] = 'forged evidence'
                    return reply

                with patch.object(self.provenance.backend, '_request', side_effect=request):
                    result = self.call('memory_search_hybrid', {'query': 'Copper Orchid'})
                self.assertTrue(result['isError'], result)
                self.assertNotIn('source_provenance', repr(result))
                self.assertNotIn('private evidence body', repr(result))

    def test_temporal_retrieval_does_not_project_current_evidence(self):
        self.append('exact')
        with patch.object(self.provenance, 'recall_graph', side_effect=AssertionError('unexpected graph lookup')):
            self.assertNotIn('source_provenance', self.search(as_of='2026-01-01T00:00:00Z'))

    def test_bounded_scope_scan_marks_graph_truncated(self):
        self.append('a-first')
        self.append('z-second')
        with patch('palimpsest.opensearch_provenance._RECALL_SCAN_LIMIT', 1):
            response = self.search()
        self.assertEqual(self.edge_ids(response), ['a-first'])
        self.assertTrue(response['source_provenance']['truncated'])


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT') == '19273',
                     'requires verified disposable OpenSearch at 127.0.0.1:19273')
class LiveRetrievalTests(RetrievalContract):
    test_current_exact_lifecycle_and_no_auto_trust = RetrievalContract.check_current_exact_lifecycle_and_no_auto_trust
    test_same_content_correction = RetrievalContract.check_same_content_correction_and_forgotten_record_do_not_inherit_evidence

    def setUp(self):
        def backend(kind):
            index = 'palimpsest-retrieval-provenance-' + kind + '-' + uuid.uuid4().hex
            store = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
            root = store._request('GET', '/', root=True)
            self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
            self.assertEqual(root['version']['distribution'], 'opensearch')
            template = '/_index_template/' + index
            self.addCleanup(store._request, 'DELETE', template, root=True, allow_not_found=True)
            self.assertIs(store._request('PUT', template, {'index_patterns': [index],
                'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'], True)
            self.addCleanup(store._request, 'DELETE', '', allow_not_found=True)
            return store

        self.initialize(backend('authority'), backend('evidence'))
