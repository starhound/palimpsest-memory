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
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_provenance import SearchFixture


class RetrievalEvidenceFixture(SearchFixture):
    def _request(self, method, path, body=None, **kwargs):
        if method == 'POST' and path == '/_search?allow_partial_search_results=false':
            assert body is not None and self.mapping is not None
            filters = body['query']['bool']['filter']
            scope = {k: v for clause in filters for k, v in clause.get('term', {}).items()}
            terms = next(clause['terms']['evidence_source_id'] for clause in filters if 'terms' in clause)
            legacy = 'evidence_source_id' not in self.mapping['properties']
            hits: list[dict[str, Any]] = []
            for ident, doc in self.docs.items():
                src = doc['_source']
                source_id = src['payload'].get('source_id')
                key = src.get('evidence_source_id')
                if legacy and 'evidence_source_id' in body.get('derived', {}):
                    key = source_id
                if any(src.get(k) != v for k, v in scope.items()) or key not in terms:
                    continue
                hits.append({'_id': ident, '_index': self.index, '_source': {
                    **{k: src[k] for k in ('resource_id', 'namespace', 'workspace')},
                    'payload': {'source_id': source_id}}})
            hits.sort(key=lambda hit: hit['_source']['resource_id'])
            return {'hits': {'hits': hits[:body['size']]}, 'timed_out': False,
                    '_shards': {'total': 1, 'successful': 1, 'skipped': 0, 'failed': 0}}
        if method == 'POST' and path == '/_mget?realtime=true':
            assert body is not None
            return {'docs': [copy.deepcopy(self.docs.get(ident, {'_id': ident, '_index': self.index, 'found': False}))
                             for ident in body['ids']]}
        return super()._request(method, path, body, **kwargs)


class RetrievalContract(unittest.TestCase):
    legacy = False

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

    def check_validity_end_during_evidence_lookup_withholds_only_ineligible_edge(self):
        query = 'Cedar Observatory'
        start = '2026-01-01T00:00:00.000100Z'
        inside = '2026-01-01T00:00:00.000199Z'
        end = '2026-01-01T00:00:00.000200Z'
        bounded = self.authority.remember(query + ' tracks lunar transit.', 'fixture', t_valid=start)
        control = self.authority.remember(query + ' tracks solar transit.', 'fixture', t_valid=start)
        previous = self.authority._read(bounded['id'])
        assert previous is not None
        self.authority._write(bounded['id'], {**previous['_source'], 'valid_to': end}, previous)
        self.append('bounded-edge', row=bounded)
        self.append('control-edge', row=control)
        self.assertEqual(self.authority.inspect(bounded['id'])['revision'], 1)

        handle = self.provenance.backend._request
        with patch('palimpsest.opensearch_authority._now', return_value=inside) as clock:
            self.assertEqual(set(self.edge_ids(self.search(query=query))), {'bounded-edge', 'control-edge'})

            def request(method, path, body=None, **kwargs):
                response = handle(method, path, body, **kwargs)
                if path.startswith('/_mget?realtime=true'):
                    clock.return_value = end
                return response

            with patch.object(self.provenance.backend, '_request', side_effect=request):
                self.assertEqual(self.edge_ids(self.search(query=query)), ['control-edge'])
            self.assertEqual(clock.return_value, end)
            self.assertEqual([row['id'] for row in self.search(query=query)['results']], [control['id']])
            self.assertEqual(self.authority.inspect(bounded['id'])['revision'], 1)

    def check_returned_records_filter_before_candidate_limit(self):
        unrelated = self.authority.remember('Synthetic unrelated recipe.', 'fixture')
        for i in range(105):
            self.append(f'a-distractor-{i:03d}', row=unrelated)
        self.append('z-match')
        with patch.object(self.provenance.backend, '_request', wraps=self.provenance.backend._request) as requests:
            response = self.search(limit=1)
        self.assertEqual([row['id'] for row in response['results']], [self.row['id']])
        self.assertEqual(self.edge_ids(response), ['z-match'])
        self.assertFalse(response['source_provenance']['truncated'])
        lookups = [call for call in requests.call_args_list if call.args[1].startswith(('/_search', '/_mget'))]
        search, readback = lookups
        self.assertEqual(search.args[:2], ('POST', '/_search?allow_partial_search_results=false'))
        self.assertEqual(search.kwargs, {})  # Backend prefixes its configured concrete index.
        query = search.args[2]
        self.assertEqual(query['size'], 101)
        self.assertEqual(query['query']['bool']['filter'], [
            {'term': {'namespace': 'synthetic'}}, {'term': {'workspace': 'workspace'}},
            {'terms': {'evidence_source_id': [self.row['id']]}}])
        self.assertEqual(query['_source'], ['namespace', 'workspace', 'resource_id', 'payload.source_id'])
        self.assertEqual('derived' in query, self.legacy)
        self.assertEqual(readback.args, ('POST', '/_mget?realtime=true',
                                        {'ids': [self.provenance.aggregates._doc_id('z-match')]}))
        self.assertEqual(readback.kwargs, {})
        self.assertFalse(any(call.args[0] in ('PUT', 'DELETE') for call in requests.call_args_list))


class SyntheticRetrievalTests(RetrievalContract):
    def setUp(self):
        self.initialize(OpenSearchFixture(), RetrievalEvidenceFixture())

    test_current_exact_lifecycle_and_no_auto_trust = RetrievalContract.check_current_exact_lifecycle_and_no_auto_trust
    test_same_content_correction = RetrievalContract.check_same_content_correction_and_forgotten_record_do_not_inherit_evidence

    test_validity_end_during_evidence_lookup = RetrievalContract.check_validity_end_during_evidence_lookup_withholds_only_ineligible_edge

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
        from datetime import datetime, timedelta

        created = datetime.fromisoformat(self.authority.inspect(self.row['id'])['updated_at'])
        observed = (created + timedelta(seconds=1)).isoformat()
        expiry = (created + timedelta(seconds=2)).isoformat()
        handle = self.provenance.backend._request
        with patch('palimpsest.opensearch_authority._now', return_value=observed) as clock:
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

    def test_explicit_review_overrides_untrusted_metadata_and_rejection_suppresses_edge(self):
        self.append('approval-review', row=self.row)
        stored = self.provenance._verified_row('approval-review')['payload']
        self.assertEqual(stored['provenance']['review_status'], 'approved')
        self.assertEqual(stored.get('review_status', 'unreviewed'), 'unreviewed')
        self.assertEqual(self.edge_ids(self.search()), ['approval-review'])

        self.provenance.review('approval-review', decision='approved', request_id='approve-review', actor='reviewer-1')
        self.assertEqual(self.edge_ids(self.search()), ['approval-review'])
        graph = self.search()['source_provenance']
        self.assertEqual(graph['edges'][0]['evidence']['review_status'], 'approved')

        self.append('rejected-review', row=self.row)
        self.provenance.review('rejected-review', decision='rejected', request_id='reject-review', actor='reviewer-1')
        self.assertEqual(self.edge_ids(self.search()), ['approval-review'])

    def test_corrupt_or_incomplete_evidence_backend_fails_closed(self):
        self.append('exact')
        handle = self.provenance.backend._request
        for flaw in ('partial search', 'foreign scope', 'foreign search index', 'unexpected source',
                     'too many hits', 'wrong document', 'foreign readback index', 'wrong lookup key',
                     'missing readback', 'tampered body'):
            with self.subTest(flaw=flaw):
                def request(method, path, body=None, *, flaw=flaw, **kwargs):
                    reply = handle(method, path, body, **kwargs)
                    if path.startswith('/_search'):
                        hits = reply['hits']['hits']
                        if flaw == 'partial search':
                            reply['_shards']['failed'] = 1
                        elif flaw == 'foreign scope':
                            hits[0]['_source']['workspace'] = 'foreign'
                        elif flaw == 'foreign search index':
                            hits[0]['_index'] = 'foreign'
                        elif flaw == 'unexpected source':
                            hits[0]['_source']['payload']['source_id'] = 'not-returned'
                        elif flaw == 'too many hits':
                            hits *= 102
                    elif path.startswith('/_mget'):
                        doc = reply['docs'][0]
                        if flaw == 'wrong document':
                            doc['_id'] = 'not-the-requested-evidence'
                        elif flaw == 'foreign readback index':
                            doc['_index'] = 'foreign'
                        elif flaw == 'wrong lookup key':
                            doc['_source']['evidence_source_id'] = 'not-returned'
                        elif flaw == 'missing readback':
                            reply['docs'].clear()
                        elif flaw == 'tampered body':
                            doc['_source']['payload']['content'] = 'forged evidence'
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

    test_returned_records_filter_before_candidate_limit = RetrievalContract.check_returned_records_filter_before_candidate_limit

    def test_lookup_includes_every_returned_record_id(self):
        other = self.authority.remember('Copper Orchid has a synthetic launch date.', 'fixture')
        self.append('second', row=other)
        self.append('first')
        with patch.object(self.provenance.backend, '_request', wraps=self.provenance.backend._request) as requests:
            response = self.search(limit=2)
        self.assertEqual({row['id'] for row in response['results']}, {self.row['id'], other['id']})
        self.assertEqual(self.edge_ids(response), ['first', 'second'])
        search, = [call for call in requests.call_args_list if call.args[1].startswith('/_search')]
        self.assertIn({'terms': {'evidence_source_id': sorted((self.row['id'], other['id']))}},
                      search.args[2]['query']['bool']['filter'])

    def test_bounded_matching_candidates_use_one_extra_hit_and_no_extra_readback(self):
        for n in range(100):
            self.append(f'match-{n:03d}')
        self.assertFalse(self.search()['source_provenance']['truncated'])
        self.append('match-100')
        with patch.object(self.provenance.backend, '_request', wraps=self.provenance.backend._request) as requests:
            response = self.search()
        ids = [f'match-{n:03d}' for n in range(100)]
        self.assertEqual(self.edge_ids(response), ids)
        self.assertTrue(response['source_provenance']['truncated'])
        readback, = [call for call in requests.call_args_list if call.args[1].startswith('/_mget')]
        self.assertEqual(readback.args[2]['ids'], [self.provenance.aggregates._doc_id(ident) for ident in ids])


class SyntheticLegacyRetrievalTests(RetrievalContract):
    legacy = True

    def setUp(self):
        evidence = RetrievalEvidenceFixture()
        OpenSearchAggregate(evidence, 'synthetic', 'workspace').initialize()
        self.initialize(OpenSearchFixture(), evidence)

    def test_legacy_lookup_failure_does_not_fall_back_to_global_scan(self):
        self.append('exact')
        backend = self.provenance.backend
        handle = backend._request

        def request(method, path, body=None, **kwargs):
            if path.startswith('/_search'):
                raise RuntimeError('derived fields unavailable')
            return handle(method, path, body, **kwargs)

        with patch.object(backend, '_request', side_effect=request) as requests:
            with self.assertRaisesRegex(RuntimeError, 'legacy evidence.*derived-field search'):
                self.provenance.recall_graph(self.authority, [self.row])
        self.assertEqual([call.args[1] for call in requests.call_args_list
                          if call.args[1].startswith(('/_search', '/_mget'))],
                         ['/_search?allow_partial_search_results=false'])
        self.assertEqual(self.provenance.read('exact')['source_id'], self.row['id'])

    def test_rejects_in_place_lookup_mapping_change(self):
        self.append('old')
        backend = self.provenance.backend
        backend.mapping = self.provenance.aggregates._mapping()
        with self.assertRaisesRegex(RuntimeError, 'index or cluster changed'):
            self.provenance.recall_graph(self.authority, [self.row])


_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


@unittest.skipUnless(_PORT, 'requires a verified disposable loopback OpenSearch node')
class LiveRetrievalContract(RetrievalContract):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')

        def backend(kind):
            index = 'palimpsest-retrieval-provenance-' + kind + '-' + uuid.uuid4().hex
            store = NativeOpenSearchVectorStore(f'http://127.0.0.1:{_PORT}', index, 2)
            root = store._request('GET', '/', root=True)
            self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
            self.assertEqual(root['name'], 'disposable-contract-node')
            self.assertEqual(root['version']['distribution'], 'opensearch')
            template = '/_index_template/' + index
            self.addCleanup(store._request, 'DELETE', template, root=True, allow_not_found=True)
            self.assertIs(store._request('PUT', template, {'index_patterns': [index],
                'template': {'settings': {'number_of_replicas': 0, 'refresh_interval': '100ms'}}},
                root=True)['acknowledged'], True)
            self.addCleanup(store._request, 'DELETE', '', allow_not_found=True)
            return store

        authority, evidence = backend('authority'), backend('evidence')
        if self.legacy:
            OpenSearchAggregate(evidence, 'synthetic', 'workspace').initialize()
        self.initialize(authority, evidence)


class LiveRetrievalTests(LiveRetrievalContract):
    test_validity_end_during_evidence_lookup = RetrievalContract.check_validity_end_during_evidence_lookup_withholds_only_ineligible_edge

    def test_authenticated_evidence_review_persists_and_suppresses_rejected_edge(self):
        self.append('review-live')
        args = {'id': 'review-live', 'decision': 'rejected', 'request_id': 'live-review-once'}
        self.assertEqual(self.edge_ids(self.search()), ['review-live'])
        self.assertTrue(self.call('memory_evidence_review', args)['isError'])
        self.assertEqual(self.provenance.read('review-live')['review_status'], 'unreviewed')

        def review():
            result = self.call('memory_evidence_review', args, writer=True)
            self.assertFalse(result['isError'], result)
            return result.get('structuredContent') or json.loads(result['content'][0]['text'])

        decision = review()
        self.assertEqual((decision['revision'], decision['review_status']), (2, 'rejected'))
        self.assertEqual(review(), decision)
        reopened = OpenSearchProvenanceService(self.provenance.backend, 'synthetic', 'workspace')
        self.assertEqual(reopened.read('review-live')['review_status'], 'rejected')
        response = self.search()
        self.assertEqual(self.edge_ids(response), [])
        self.assertEqual([row['id'] for row in response['results']], [self.row['id']])

    def test_temporal_recall_does_not_reuse_current_provenance(self):
        original = self.authority.remember('Silver Orchid is a synthetic project.', 'fixture',
                                           t_valid='2026-01-01T00:00:00Z')
        revised = self.authority.correct(original['id'], original['content'], 'corrected', 1,
                                         t_valid='2026-02-01T00:00:00Z')
        self.append('historical', row=original)
        self.append('current', row=revised)
        with patch.object(self.provenance, 'recall_graph', wraps=self.provenance.recall_graph) as graph:
            for selectors, revisions in (
                ({'as_of': '2026-01-31T23:59:59Z'}, [1]),
                ({'as_of': '2026-02-01T00:00:00Z'}, [2]),
                ({'overlap_start': '2026-01-01T00:00:00Z',
                  'overlap_end': '2026-03-01T00:00:00Z'}, [1, 2]),
            ):
                with self.subTest(selectors=selectors):
                    response = self.search(query='Silver Orchid', **selectors)
                    self.assertEqual(sorted(row['revision'] for row in response['results']
                                            if row['id'] == original['id']), revisions)
                    self.assertNotIn('source_provenance', response)
            graph.assert_not_called()
        self.assertEqual(self.edge_ids(self.search(query='Silver Orchid')), ['current'])
        self.provenance.stale_revalidate('current', source_hash='0' * 64, request_id='silver-drift')
        self.assertEqual(self.edge_ids(self.search(query='Silver Orchid')), [])
        with self.assertRaises(AggregateConflict):
            self.provenance.read('current')

    test_current_exact_lifecycle_and_no_auto_trust = RetrievalContract.check_current_exact_lifecycle_and_no_auto_trust
    test_same_content_correction = RetrievalContract.check_same_content_correction_and_forgotten_record_do_not_inherit_evidence
    test_returned_records_filter_before_candidate_limit = RetrievalContract.check_returned_records_filter_before_candidate_limit


class LiveLegacyRetrievalTests(LiveRetrievalContract):
    legacy = True
    test_returned_records_filter_before_candidate_limit = RetrievalContract.check_returned_records_filter_before_candidate_limit
