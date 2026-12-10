"""Synthetic contract tests; no OpenSearch or embedding endpoint is used."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import AuthorizationError
from palimpsest import opensearch_retrieval_controls as controls
from palimpsest.identity import Identity
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.search_pagination import CursorError
from palimpsest.security import Principal
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

QUERY = 'Orchid inventory'
TEXTS = ('Orchid inventory has shelves made of copper',
         'Orchid inventory has cedar shelves',
         'Orchid inventory has a maple drawer')


class BoundedFixture(OpenSearchFixture):
    def _request(self, method, path, body=None, **kwargs):
        response = super()._request(method, path, body, **kwargs)
        if path.startswith('/_search?'):
            assert isinstance(response, dict) and body is not None
            response['hits']['hits'] = response['hits']['hits'][:body['size']]
        return response


class RetrievalControlsTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                      'REMOTE_GPU_EMBEDDING_URL': '',
                                      'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
                                      'LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.backend = BoundedFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'test-ns', 'test-ws')
        self.authority.initialize()
        self.principal = Principal('reader-id', 'reader', 'test', 'test-ws', 'agent', 'credential-a')
        self.controls = controls.OpenSearchRetrievalControls(self.authority)
        for text in TEXTS:
            self.authority.remember(text, 'synthetic')

    def page(self, **kwargs):
        return self.controls.search_page(**{'query': QUERY, 'limit': 1, 'principal': self.principal, **kwargs})

    def search(self, **kwargs):
        return self.controls.search(**{'query': QUERY, 'limit': 20, 'principal': self.principal, **kwargs})

    def collect(self, first, **kwargs):
        rows = list(first['results'])
        cursor = first['next_cursor']
        while cursor is not None:
            page = self.page(cursor=cursor, **kwargs)
            rows.extend(page['results'])
            cursor = page['next_cursor']
        return rows

    def test_negative_constraint_matches_sqlite_on_common_admitted_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            sqlite = Store(Path(temp) / 'memory.db', namespace='test-ns', workspace='test-ws')
            for text in TEXTS:
                remember_verified(sqlite, text, 'synthetic')
            service = Service(sqlite)
            security = service.security
            assert security is not None
            synthetic = security.provision('reader', 'test', 'test-ws', 'read-write')
            sqlite_principal = security.authenticate(synthetic['token'])
            for negative in ([], ['COPPER SHELF'], ['copper shelves'], ['maple', 'cedar'],
                             ['the and', ''], ['copper drawer'], ['orchid']):
                with self.subTest(negative=negative):
                    sqlite_result = service.dispatch('retrieval_attribution',
                        {'query': QUERY, 'limit': 20, 'negative': negative}, principal=sqlite_principal)
                    expected = {row['content'] for row in sqlite_result['attributions']}
                    ordinary = self.search(negative=negative)
                    self.assertEqual({row['content'] for row in ordinary}, expected)
                    first = self.page(limit=3, negative=negative)
                    self.assertEqual(self.collect(first, limit=3, negative=negative), ordinary)
                    self.assertEqual(first['snapshot_result_count'], len(expected))
                    self.assertEqual(first['retrieval_status'], 'supported' if expected else 'insufficient_evidence')
            self.assertEqual(self.search(), self.authority.search(QUERY, 20))

    def test_prefetch_uses_common_eligible_candidates_and_binds_cursor(self):
        self.authority = OpenSearchAuthority(BoundedFixture(), Embeddings(), 'test-ns', 'test-ws', operational=True)
        self.authority.initialize()
        self.controls = controls.OpenSearchRetrievalControls(self.authority)
        for text in TEXTS:
            self.authority.remember(text, 'synthetic')
        operational = f'{QUERY} copper cabinet'
        self.authority.remember(operational, 'synthetic', category='operational')
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            sqlite = Store(Path(temp) / 'memory.db', namespace='test-ns', workspace='test-ws')
            for text in TEXTS:
                remember_verified(sqlite, text, 'synthetic', category='general')
            remember_verified(sqlite, operational, 'synthetic', category='operational')
            for prefetch in (False, True):
                with self.subTest(prefetch=prefetch):
                    expected = self.authority.search(QUERY, 20, prefetch=prefetch)
                    self.assertEqual({r['content'] for r in expected},
                                     {r['content'] for r in sqlite.search(QUERY, limit=20, prefetch=prefetch)})
                    self.assertEqual(operational in {r['content'] for r in expected}, not prefetch)
                    self.assertEqual(self.search(prefetch=prefetch), expected)
                    first = self.page(prefetch=prefetch, negative=['copper'])
                    self.assertIsNotNone(first['next_cursor'])
                    with patch.object(self.authority, '_search_chunk', side_effect=AssertionError('search rerun')):
                        self.assertEqual(self.collect(first, prefetch=prefetch, negative=['copper']),
                                         [r for r in expected if 'copper' not in r['content']])
                        with self.assertRaises(CursorError):
                            self.page(cursor=first['next_cursor'], prefetch=not prefetch, negative=['copper'])

    def test_prefetch_failure_never_retries_without_the_control(self):
        with patch.object(self.authority, '_search_chunk', side_effect=RuntimeError('synthetic')) as search:
            with self.assertRaisesRegex(RuntimeError, '^OpenSearch retrieval controls unavailable$'):
                self.search(prefetch=True)
            search.assert_called_once_with(QUERY, 20, prefetch=True)

    def test_filters_after_native_window_without_topping_up_ordinary_search(self):
        first = self.authority.search(QUERY, 1)[0]
        self.assertEqual(self.search(limit=1, negative=[first['content']]), [])
        self.assertEqual(self.page(negative=[first['content']])['snapshot_result_count'], 2)

    def test_pagination_is_stable_replayable_and_bounded_to_native_window(self):
        for index in range(23):
            self.authority.remember(f'{QUERY} item {index}', 'synthetic')
        expected = self.authority.search(QUERY, 20)
        self.assertEqual(len(expected), 20)
        first = self.page(limit=7)
        token = first['next_cursor']
        self.assertEqual(first['candidate_window'], 'bounded_native_current_results')
        self.assertEqual(first['snapshot_result_count'], 20)
        self.assertEqual(first['snapshot_transition'], 'new_snapshot')
        self.authority.remember(f'{QUERY} newly inserted', 'synthetic')
        with patch.object(self.authority, '_search_chunk', side_effect=AssertionError('search rerun')):
            continued = self.page(limit=7, cursor=token)
            self.assertEqual(continued, self.page(limit=7, cursor=token))
            self.assertEqual(continued['snapshot_transition'], 'continuation')
            self.assertEqual(self.collect(first, limit=7), expected)
        self.assertIsNone(self.page(limit=100)['next_cursor'])

    def test_chunked_search_keeps_native_fusion_order_and_scores(self):
        query = ((QUERY + ' ') * 105).strip()
        expected = self.authority.search(query, 20)
        first = self.page(query=query)
        self.assertTrue(expected)
        self.assertEqual(self.collect(first, query=query), expected)

    def test_query_wrapper_uses_normalized_chunked_materialization_but_raw_cursor_binding(self):
        first_chunk = 'What ' + ('Orchid inventory ' * 58).rstrip()
        second_chunk = 'Can you tell me where Orchid inventory'
        for row in self.authority.search(QUERY, 20):
            self.authority.correct(row['id'], f"You can find {row['content']} here.", 'synthetic', row['revision'])
        query = f'{first_chunk}\n{second_chunk}'
        wrapped = f'Can you tell me {query}'
        expected = self.authority.search(query, 20)
        self.assertEqual(len(expected), len(TEXTS))
        for materialize in (self.search, self.page):
            with self.subTest(materialize=materialize.__name__), \
                    patch.object(self.authority, '_search_chunk', wraps=self.authority._search_chunk) as search, \
                    patch.object(self.authority, '_full_query_supported', wraps=self.authority._full_query_supported) as support:
                results = materialize(query=wrapped)
                self.assertEqual([call.args[0] for call in search.call_args_list], [first_chunk, second_chunk])
                self.assertEqual([call.args[0] for call in support.call_args_list], [query] * len(expected))
                if isinstance(results, list):
                    self.assertEqual(results, expected)
                else:
                    cursor = results['next_cursor']
                    self.assertIsNotNone(cursor)
                    self.assertEqual(self.collect(results, query=wrapped), expected)
                    with self.assertRaises(CursorError):
                        self.page(query=query, cursor=cursor)

    def test_query_wrapper_cursor_rejects_stale_support_version_before_readback(self):
        query = f'What {QUERY}'
        with patch.object(controls, 'QUERY_SUPPORT_VERSION', 'query-support-v1', create=True):
            stale = self.page(query=query)['next_cursor']
            self.assertIsNotNone(stale)
            self.assertTrue(self.page(query=query, cursor=stale)['results'])
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            with self.assertRaises(CursorError):
                self.page(query=query, cursor=stale)
        request.assert_not_called()

    def test_chunked_paging_on_wire_requires_full_query_support(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import create_authority_app
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.opensearch_authority import _query_chunks
        from palimpsest.security import AuthenticationError

        first_chunk = ('Orchid ledger ' * 70).strip()
        second_chunk = ('Copper cabinet ' * 12).strip()
        query = f'{first_chunk}\n{second_chunk}'
        self.assertEqual(_query_chunks(query), [first_chunk, second_chunk])
        chunk_only = self.authority.remember('Orchid ledger has a cedar shelf', 'synthetic')['id']
        full_query = {self.authority.remember(text, 'synthetic')['id'] for text in (
            'Orchid ledger is in the copper cabinet with a maple drawer',
            'Orchid ledger is in the copper cabinet with a brass handle',
        )}
        window, prefetch = controls.NATIVE_WINDOW, False
        self.assertIn(chunk_only, {row['id'] for row in self.authority.search(first_chunk, window, prefetch=prefetch)})
        self.assertNotIn(chunk_only, {row['id'] for row in self.authority.search(second_chunk, window, prefetch=prefetch)})

        token = 'r' * 32
        principal = self.principal

        class Registry:
            namespace, workspace = 'test-ns', 'test-ws'

            def authenticate(self, value, workspace=None):
                if value != token or workspace != self.workspace:
                    raise AuthenticationError('unauthorized')
                return principal

        app = create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(Registry()))
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as transport:
            def call(name, limit, **options):
                response = transport.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                          'Authorization': 'Bearer ' + token}, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                        'name': name, 'arguments': {'query': query, 'limit': limit, 'prefetch': prefetch, **options},
                    }})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()['result']
                self.assertFalse(result.get('isError'), result)
                return result

            ordinary = call('memory_search_hybrid', window)
            expected = json.loads(ordinary['content'][0]['text'])['results']
            self.assertCountEqual([row['id'] for row in expected], full_query)
            tool = 'memory_search_hybrid_page'
            page = call(tool, 1)['structuredContent']
            rows = page['results'][:]
            self.assertIsNotNone(page['next_cursor'])
            with patch.object(self.authority, '_search_chunk', side_effect=AssertionError('search rerun')) as search:
                while page['next_cursor'] is not None:
                    page = call(tool, 1, cursor=page['next_cursor'])['structuredContent']
                    rows.extend(page['results'])
                search.assert_not_called()
            self.assertEqual([row['id'] for row in rows], [row['id'] for row in expected])
            self.assertEqual(rows, expected)
            self.assertEqual(page['snapshot_result_count'], len(expected))

    def test_cursor_authentication_binding_and_invalid_inputs(self):
        cursor = self.page(negative=['maple'])['next_cursor']
        self.assertIsNotNone(cursor)
        for secret in (QUERY, 'maple', self.principal.credential_id, *self.backend.documents):
            self.assertNotIn(secret, cursor)
        with patch.object(self.backend, '_request', side_effect=AssertionError('invalid request reached backend')):
            for kwargs in ({'query': QUERY + ' revised'}, {'limit': 2}, {'negative': ['cedar']},
                           {'principal': Principal('reader-id', 'reader', 'test', 'test-ws', 'agent', 'credential-b')},
                           {'principal': Identity('other', 'test', 'test-ws')}):
                with self.subTest(kwargs=kwargs), self.assertRaises(CursorError):
                    self.page(**{'cursor': cursor, 'negative': ['maple'], **kwargs})
            ident, _, signature = cursor.split('.')
            for bad in ('', 'a' * 161, 4, f'{ident}.2.{signature}', cursor[:-1] + ('1' if cursor[-1] == '0' else '0'),
                        'é' + cursor[1:]):
                with self.subTest(bad=bad), self.assertRaises(CursorError):
                    self.page(cursor=bad, negative=['maple'])
            with self.assertRaises(AuthorizationError):
                self.page(cursor=cursor, principal=Identity('reader', 'test', 'foreign'))
            for kwargs in ({'query': ''}, {'limit': True}, {'limit': 101}, {'negative': 'maple'},
                           {'negative': [False]}, {'negative': ['x' * 257]}, {'negative': ['x'] * 17},
                           {'as_of': '2001-01-01'}, {'prefetch': 1}, {'resolve': False}, {'expansion_policy': {}}):
                with self.subTest(kwargs=kwargs), self.assertRaises((ValueError, TypeError)):
                    self.page(**kwargs)
            other = controls.OpenSearchRetrievalControls(self.authority)
            with self.assertRaises(CursorError):
                other.search_page(QUERY, limit=1, cursor=cursor, principal=self.principal, negative=['maple'])

    def test_whole_snapshot_is_revalidated_not_just_next_slice(self):
        for index, mutate in enumerate((
            lambda ident, rev: self.authority.correct(ident, f'{QUERY} changed', 'synthetic', rev),
            lambda ident, rev: self.authority.set_retention(ident, '2099-01-01T00:00:00Z', expected_revision=rev),
            lambda ident, rev: self.authority.forget(ident, rev),
        )):
            with self.subTest(index=index):
                self.controls = controls.OpenSearchRetrievalControls(self.authority)
                first = self.page()
                victims = self.search()
                victim = victims[0 if index < 2 else -1]
                mutate(victim['id'], victim['revision'])
                with self.assertRaises(CursorError):
                    self.page(cursor=first['next_cursor'])
        victim = self.search()[0]
        expiry = '2099-01-01T00:00:00Z'
        self.authority.set_retention(victim['id'], expiry, expected_revision=victim['revision'])
        first = self.page()
        with patch('palimpsest.opensearch_authority._now', return_value=expiry), self.assertRaises(CursorError):
            self.page(cursor=first['next_cursor'])
        first = self.page()
        self.backend.index_uuid = 'replacement'
        with self.assertRaises(RuntimeError):
            self.page(cursor=first['next_cursor'])

    def test_scope_and_policy_version_are_bound_and_foreign_rows_are_refused(self):
        first = self.page()
        with patch.object(self.authority, 'namespace', 'foreign'), self.assertRaises(CursorError):
            self.page(cursor=first['next_cursor'])
        with patch.object(controls, 'ORDER_VERSION', 'changed'), self.assertRaises(CursorError):
            self.page(cursor=first['next_cursor'])
        victim = first['results'][0]['id']
        self.backend.documents[victim]['_source']['workspace'] = 'foreign'
        with self.assertRaises(CursorError):
            self.page(cursor=first['next_cursor'])
        self.assertNotIn(victim, {row['id'] for row in self.search()})

    def test_initial_readback_rejects_stale_rank_and_missing_docs(self):
        target = self.search()[0]['id']
        original = self.authority._search_chunk

        def changed(*args, **kwargs):
            rows = original(*args, **kwargs)
            # Same public document/revision, different CAS version (an ABA replacement).
            self.backend.documents[target]['_seq_no'] += 100
            return rows

        with patch.object(self.authority, '_search_chunk', side_effect=changed):
            self.assertNotIn(target, {row['id'] for row in self.page(limit=20)['results']})
        self.backend.stale = copy.deepcopy(list(self.backend.documents.values()))
        self.backend.documents.pop(target)
        self.assertNotIn(target, {row['id'] for row in self.search()})

    def test_capacity_refuses_without_eviction_and_expired_cursor_is_not_reused(self):
        clock = 10.0
        with patch.object(controls, 'MAX_SNAPSHOTS', 2), patch.object(controls, 'MAX_OWNER_SNAPSHOTS', 1):
            with patch.object(controls.time, 'monotonic', return_value=clock):
                first = self.page()
                with self.assertRaisesRegex(CursorError, 'capacity'):
                    self.page()
                second = self.page(principal=Identity('second', 'test', 'test-ws'))
                self.assertIsNotNone(second['next_cursor'])
                with self.assertRaisesRegex(CursorError, 'capacity'):
                    self.page(principal=Identity('third', 'test', 'test-ws'))
                self.assertTrue(self.page(cursor=first['next_cursor'])['results'])
                self.assertIsNone(self.page(limit=100)['next_cursor'])
            with patch.object(controls.time, 'monotonic', return_value=clock + controls.TTL_SECONDS):
                with self.assertRaises(CursorError):
                    self.page(cursor=first['next_cursor'])
                self.assertIsNotNone(self.page()['next_cursor'])

    def test_incomplete_readback_fails_closed(self):
        first = self.page()
        with patch.object(self.authority, '_recall_docs', side_effect=RuntimeError('synthetic internal marker')):
            with self.assertRaisesRegex(RuntimeError, '^OpenSearch retrieval controls unavailable$'):
                self.page(cursor=first['next_cursor'])
