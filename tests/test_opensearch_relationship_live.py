"""Opt-in relationship recall checks on a disposable loopback OpenSearch node."""
import os
import unittest
import uuid
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_relationship import NAMESPACE, QUERY, TEXTS, WORKSPACE

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
_NOW = '2026-11-01T00:00:00Z'


@unittest.skipUnless(_PORT, 'requires an explicit disposable loopback OpenSearch port')
class LiveOpenSearchRelationshipTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        index = 'palimpsest-relationship-contract-' + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', index, 2)
        root = self.backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        template = '/_index_template/' + index
        self.addCleanup(self.backend._request, 'DELETE', template, root=True, allow_not_found=True)
        result = self.backend._request('PUT', template, {
            'index_patterns': [index],
            'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)
        self.assertIs(result.get('acknowledged'), True)
        self.addCleanup(self.backend._request, 'DELETE', '', allow_not_found=True)

        clock = patch('palimpsest.opensearch_authority._now', return_value=_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        sqlite = patch('sqlite3.connect', side_effect=AssertionError('authority must not open SQLite'))
        sqlite.start()
        self.addCleanup(sqlite.stop)
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), NAMESPACE, WORKSPACE)
        self.authority.initialize()
        self.ids = tuple(self.authority.remember(text, 'evaluation:fixture',
                                                t_valid='2026-01-02T00:00:00Z')['id'] for text in TEXTS)

    def test_current_route_does_not_change_default_retrieval(self):
        direct = self.authority.search('Atlas owner')
        self.assertEqual([row['id'] for row in direct], [self.ids[0]])
        self.assertEqual(self.authority.search(QUERY), [])

        result = self.authority._search_relationships(QUERY, policy={}, prefetch=True)
        self.assertEqual(result.result_ids, self.ids)
        chain, = result.chains
        self.assertEqual(chain.witness_ids, self.ids)
        self.assertEqual(chain.bridges, ('mira', 'platform'))
        self.assertEqual(chain.supported_clauses, (0,))
        self.assertEqual(result.truncation_reasons, ())

        self.assertEqual(self.authority.search(QUERY), [])
        self.assertEqual(self.authority.search('Atlas owner'), direct)

    def test_stale_middle_witness_suppresses_route_even_at_result_limit_one(self):
        current = self.authority._search_relationships(QUERY, limit=1, policy={})
        self.assertEqual(current.result_ids, self.ids[:1])
        self.assertEqual([chain.witness_ids for chain in current.chains], [self.ids])
        self.assertEqual(current.truncation_reasons, ('result_limit',))

        middle = self.ids[1]
        request = self.backend._request
        search_hits = []
        readbacks = []

        def observe_request(method, path, body=None, **kwargs):
            if path.startswith('/_mget?realtime=true') and len(readbacks) == 1:
                # Keep the bridge text intact; only a new revision invalidates its proof.
                corrected = self.authority.correct(middle, TEXTS[1], 'evaluation:correction', 1)
                self.assertEqual(corrected['revision'], 2)
            response = request(method, path, body, **kwargs)
            if path == '/_search?allow_partial_search_results=false':
                search_hits.extend(hit for hit in response['hits']['hits'] if hit['_id'] == middle)
            if path.startswith('/_mget?realtime=true'):
                readbacks.append({doc['_id']: doc for doc in response['docs']})
            return response

        with patch.object(self.backend, '_request', side_effect=observe_request):
            result = self.authority._search_relationships(QUERY, limit=1, policy={})

        hit, = search_hits
        admitted, revalidated = readbacks
        self.assertEqual(set(admitted), set(self.ids))
        self.assertEqual(set(revalidated), set(self.ids))
        for token in ('_seq_no', '_primary_term'):
            self.assertEqual(hit[token], admitted[middle][token])
        self.assertGreater(revalidated[middle]['_seq_no'], hit['_seq_no'])
        self.assertEqual(revalidated[middle]['_source']['revision'], 2)
        self.assertEqual(result.result_ids, ())
        self.assertEqual(result.chains, ())
        self.assertEqual(result.truncation_reasons, ('result_limit', 'witness_revalidation'))
