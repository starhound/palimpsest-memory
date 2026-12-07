import hashlib
import os
import tempfile
import unittest
import uuid
from pathlib import Path

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_aggregate import AggregateConflict, OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class SearchFixture(Fixture):
    def _request(self, method, path, body=None, **kwargs):
        if method == 'POST' and path.startswith('/_search'):
            hits = []
            for doc in self.docs.values():
                row = doc['_source']
                ident = row['resource_id']
                if ident.startswith('bsc-'):
                    hits.append({'_id': doc['_id'], '_index': self.index, '_source': {'resource_id': ident, 'namespace': row['namespace'], 'workspace': row['workspace']}, 'sort': [ident]})
            hits.sort(key=lambda hit: hit['sort'])
            if 'search_after' in body:
                hits = [hit for hit in hits if hit['sort'] > body['search_after']]
            return {'timed_out': False, '_shards': {'failed': 0}, 'hits': {'hits': hits[:body['size']]}}
        return super()._request(method, path, body, **kwargs)


def assert_canary_source_excluded(test, bsc, remember, put_canary):
    control = remember('Synthetic control', 'fixture')
    canary = remember('Synthetic probe', 'canary')
    bsc.bsc_put_association('Cedar', 'owner', 'Mira', memory_id=control['id'], dimensions=512)
    sequence = bsc.bsc_put_sequence(['review', 'approve'], memory_id=control['id'], dimensions=512)
    put_canary(sequence, canary)
    test.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=512), [('Mira', 1.0)])
    with test.subTest(kind='association'):
        test.assertEqual(bsc.bsc_query_association('Orchid', 'owner', ['Mira'], dimensions=512), [])
    with test.subTest(kind='sequence'):
        results = bsc.bsc_query_sequence(['review', 'approve'], dimensions=512)
        test.assertEqual([(r['id'], r['memory_id'], r['score']) for r in results], [(sequence['id'], control['id'], 1.0)])


def put_legacy_canary(bsc, sequence, canary):
    # Pre-gate OpenSearch could persist correctly bound canary projections.
    # Copy real projection payloads with only the source link changed.
    orphan = bsc.bsc_put_association('Orchid', 'owner', 'Mira', dimensions=512)
    association_payload = bsc.repo._read(orphan['id'])['_source']['payload']
    bsc.repo.update(orphan['id'], expected_revision=1, changes={'retired': True}, request_id='retire-standalone')
    sequence_payload = bsc.repo._read(sequence['id'])['_source']['payload']
    binding = {'authority': list(bsc.authority._pin), 'revision': canary['revision'],
               'content_sha256': hashlib.sha256(canary['content'].encode()).hexdigest()}
    for payload in (association_payload, sequence_payload):
        args = dict(payload['args'], memory_id=canary['id'])
        key = 'legacy-canary-' + payload['kind']
        bsc.repo.create('bsc-' + key, dict(payload, args=args, binding=binding), request_id=key)


class SQLiteLiteralBSCBehaviorTests(unittest.TestCase):
    def test_canary_source_is_excluded_from_both_query_kinds(self):
        from palimpsest.store import Store
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            store = Store(Path(directory) / 'synthetic.sqlite3')

            def put_canary(_sequence, canary):
                store.bsc_put_association('Orchid', 'owner', 'Mira', memory_id=canary['id'], dimensions=512)
                store.bsc_put_sequence(['review', 'approve'], memory_id=canary['id'], dimensions=512)

            def remember(content, source):
                row = remember_verified(store, content, 'fixture')
                if source == 'canary':
                    # Repair refuses canaries. Isolate the read gate by starting
                    # with verified evidence, then labelling it a canary.
                    with store._connection(write=True) as db:
                        db.execute('UPDATE memories SET source=? WHERE id=?', (source, row['id']))
                return row

            assert_canary_source_excluded(self, store, remember, put_canary)


class LiteralBSCTests(unittest.TestCase):
    def test_canary_source_is_excluded_from_both_query_kinds(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        assert_canary_source_excluded(self, bsc, source.remember,
                                      lambda *args: put_legacy_canary(bsc, *args))

    def test_new_canary_links_are_rejected(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        canary = source.remember('Synthetic probe', 'canary')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        with self.assertRaisesRegex(ValueError, 'linked memory not available'):
            bsc.bsc_put_association('Orchid', 'owner', 'Mira', memory_id=canary['id'], dimensions=256)
        with self.assertRaisesRegex(ValueError, 'linked memory not available'):
            bsc.bsc_put_sequence(['review', 'approve'], memory_id=canary['id'], dimensions=256)
        self.assertEqual(repo.backend.docs, {})

    def test_linked_source_without_a_validity_start_is_not_returned(self):
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Synthetic control', 'fixture')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, source)
        bsc.bsc_put_sequence(['review'], memory_id=memory['id'], dimensions=256)
        self.assertEqual(len(bsc.bsc_query_sequence(['review'], dimensions=256)), 1)
        current = source._read(memory['id'])
        assert current is not None
        source._write(memory['id'], dict(current['_source'], valid_from=None), current)
        self.assertEqual(bsc.bsc_query_sequence(['review'], dimensions=256), [])

    def test_authenticated_mcp_association_lifecycle(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, authority)
        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(authority, AuthorityCredentials(reader, writer, 'workspace'), literal_bsc=bsc)
        record = authority.remember('Cedar owner Mira', 'synthetic')['id']
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(token, name, **args):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                    'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                    'params': {'name': name, 'arguments': {'dimensions': 256, **args}}}).json()['result']

            put = {'subject': 'Cedar', 'relation': 'owner', 'value': 'Mira', 'memory_id': record}
            self.assertTrue(call(reader, 'memory_bsc_put_association', **put)['isError'])
            self.assertEqual(repo.backend.docs, {})
            self.assertFalse(call(writer, 'memory_bsc_put_association', **put)['isError'])
            query = {'subject': 'Cedar', 'relation': 'owner', 'candidates': ['Mira']}
            result = call(reader, 'memory_bsc_query_association', **query)
            self.assertEqual(result['structuredContent']['result'], [['Mira', 1.0]])
            authority.forget(record, 1)
            result = call(reader, 'memory_bsc_query_association', **query)
            self.assertEqual(result['structuredContent']['result'], [])

    def test_query_sequence_and_association_role(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        bsc.bsc_put_association('Cedar', 'owner', 'Mira', role='primary', dimensions=256)
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], role='primary', dimensions=256), [('Mira', 1.0)])
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=256), [])
        put = bsc.bsc_put_sequence(['one', 'two'], dimensions=256)
        result = bsc.bsc_query_sequence(['one', 'two'], dimensions=256)
        self.assertEqual((result[0]['id'], result[0]['score'], result[0]['items']), (put['id'], 1.0, ['one', 'two']))

    def test_linked_sources_fail_closed_until_authority_eligibility_is_supported(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        with self.assertRaises(NotImplementedError):
            bsc.bsc_put_association('Cedar', 'owner', 'Mira', memory_id='source', dimensions=256)
        self.assertEqual(repo.backend.docs, {})

    def test_linked_source_is_rechecked_after_scoring(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_sequence(['one'], memory_id=memory['id'], dimensions=256)
        self.assertEqual(len(service.bsc_query_sequence(['one'], dimensions=256)), 1)
        similarity = holographic.similarity
        def forget_during_score(*args):
            source.forget(memory['id'], 1)
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=forget_during_score):
            self.assertEqual(service.bsc_query_sequence(['one'], dimensions=256), [])

    def test_standalone_changed_during_scoring_is_not_returned(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        record = service.bsc_put_sequence(['one'], dimensions=256)
        similarity = holographic.similarity
        def change(*args):
            repo.update(record['id'], expected_revision=1, changes={'changed': True}, request_id='change')
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=change):
            self.assertEqual(service.bsc_query_sequence(['one'], dimensions=256), [])

    def test_linked_association_does_not_survive_source_expiry_or_revision(self):
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        source = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_association('A', 'B', 'C', memory_id=memory['id'], dimensions=256)
        self.assertEqual(service.bsc_query_association('A', 'B', ['C'], dimensions=256), [('C', 1.0)])
        source.set_retention(memory['id'], '2020-01-01T00:00:00Z', expected_revision=1)
        self.assertEqual(service.bsc_query_association('A', 'B', ['C'], dimensions=256), [])

    def test_all_scoring_precedes_final_projection_readback(self):
        from unittest.mock import patch

        from palimpsest import holographic
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        service.bsc_put_sequence(['one'], dimensions=256, request_id='a')
        service.bsc_put_sequence(['two'], dimensions=256, request_id='b')
        order = service._rows()
        first = order[0]['resource_id']
        similarity = holographic.similarity
        calls = 0
        def change(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                repo.update(first, expected_revision=1, changes={'changed': True}, request_id='change')
            return similarity(*args)
        with patch.object(holographic, 'similarity', side_effect=change):
            results = service.bsc_query_sequence(['one'], dimensions=256)
        self.assertEqual(len(results), 1)
        self.assertNotEqual(results[0]['id'], first)

    def test_search_pages_beyond_one_thousand(self):
        import copy

        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        backend = SearchFixture()
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        service.bsc_put_sequence(['one'], dimensions=256)
        template = next(iter(backend.docs.values()))
        for i in range(1001):
            ident = f'bsc-page-{i:04d}'
            doc = copy.deepcopy(template)
            doc['_id'] = repo._doc_id(ident)
            doc['_source']['resource_id'] = ident
            backend.docs[doc['_id']] = doc
        self.assertEqual(len(service.bsc_query_sequence(['one'], dimensions=256)), 1002)

    def test_linked_source_cannot_move_to_another_authority_index(self):
        import copy

        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
        backend = OpenSearchFixture()
        source = OpenSearchAuthority(backend, Embeddings(), 'synthetic', 'workspace')
        source.initialize()
        memory = source.remember('Orchid source', 'test')
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, source)
        service.bsc_put_sequence(['one'], memory_id=memory['id'], dimensions=256)
        other = OpenSearchFixture()
        other.mapping = copy.deepcopy(backend.mapping)
        other.documents = copy.deepcopy(backend.documents)
        other.index_uuid = 'another-index'
        replacement = OpenSearchAuthority(other, Embeddings(), 'synthetic', 'workspace')
        replacement.verify()
        self.assertEqual(OpenSearchLiteralBSC(repo, replacement).bsc_query_sequence(['one'], dimensions=256), [])

    def test_bounds_and_principal_scope(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from palimpsest.security import Principal, RoleError
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        agent = Principal('id', 'agent', 'deployment', 'workspace', 'agent', 'credential')
        foreign = Principal('id', 'agent', 'deployment', 'foreign', 'admin', 'credential')
        with self.assertRaises(RoleError):
            service.bsc_put_sequence(['x'], dimensions=256, principal=agent)
        with self.assertRaises(RoleError):
            service.bsc_query_sequence(['x'], dimensions=256, principal=foreign)
        for items in ([], ['x'] * 257, ['']):
            with self.assertRaises(ValueError):
                service.bsc_put_sequence(items, dimensions=256)
        for dimension in (True, 255, 65537):
            with self.assertRaises(ValueError):
                service.bsc_query_sequence(['x'], dimensions=dimension)
        self.assertEqual(repo.backend.docs, {})

    def test_invalid_expiry_is_rejected_before_write(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(SearchFixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        with self.assertRaises(ValueError):
            service.bsc_put_sequence(['x'], dimensions=256, expires_at='not-an-instant')
        self.assertEqual(repo.backend.docs, {})

    def test_association_replay_and_conflict(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        repo = OpenSearchAggregate(Fixture(), 'synthetic', 'workspace')
        repo.initialize()
        service = OpenSearchLiteralBSC(repo, None)
        first = service.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='one')
        self.assertEqual(first, service.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='one'))
        with self.assertRaises(AggregateConflict):
            service.bsc_put_association('Cedar', 'owner', 'Other', dimensions=256, request_id='one')


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT') == '19273', 'requires disposable loopback cluster')
class LiveLiteralBSCTests(unittest.TestCase):
    def test_real_opensearch(self):
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        index = 'literal-bsc-contract-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', index, 2)
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        template = '/_index_template/' + index
        self.addCleanup(backend._request, 'DELETE', template, root=True, allow_not_found=True)
        self.assertTrue(backend._request('PUT', template, {'index_patterns': [index], 'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'])
        self.addCleanup(backend._request, 'DELETE', '', allow_not_found=True)
        repo = OpenSearchAggregate(backend, 'synthetic', 'workspace')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, None)
        first = bsc.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='live')
        self.assertEqual(bsc.bsc_put_association('Cedar', 'owner', 'Mira', dimensions=256, request_id='live'), first)
        self.assertEqual(bsc.bsc_query_association('Cedar', 'owner', ['Mira'], dimensions=256), [('Mira', 1.0)])
        seq = bsc.bsc_put_sequence(['one', 'two'], dimensions=256)
        self.assertEqual(bsc.bsc_query_sequence(['one', 'two'], dimensions=256)[0]['id'], seq['id'])
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings
        source_index = 'literal-bsc-source-' + uuid.uuid4().hex
        source_backend = NativeOpenSearchVectorStore('http://127.0.0.1:19273', source_index, 2)
        source_template = '/_index_template/' + source_index
        self.addCleanup(source_backend._request, 'DELETE', source_template, root=True, allow_not_found=True)
        self.assertTrue(source_backend._request('PUT', source_template, {'index_patterns': [source_index], 'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'])
        self.addCleanup(source_backend._request, 'DELETE', '', allow_not_found=True)
        authority = OpenSearchAuthority(source_backend, Embeddings(), 'synthetic', 'workspace')
        authority.initialize()
        memory = authority.remember('Orchid source', 'test')
        linked = OpenSearchLiteralBSC(repo, authority)
        projection = linked.bsc_put_sequence(['linked'], memory_id=memory['id'], dimensions=256)
        self.assertIn(projection['id'], [r['id'] for r in linked.bsc_query_sequence(['linked'], dimensions=256)])
        authority.forget(memory['id'], 1)
        self.assertNotIn(projection['id'], [r['id'] for r in linked.bsc_query_sequence(['linked'], dimensions=256)])
        assert_canary_source_excluded(self, linked, authority.remember,
                                      lambda *args: put_legacy_canary(linked, *args))
