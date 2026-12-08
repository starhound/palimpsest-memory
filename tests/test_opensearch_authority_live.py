"""Opt-in black-box checks against a dedicated disposable OpenSearch node.

Set PALIMPSEST_TEST_OPENSEARCH_PORT to the node's loopback HTTP port. The
node must be named palimpsest-authority-contract-test. Tests create unique
indexes and never reuse a configured or production index.
"""
import json
import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from tests.test_opensearch_authority import Embeddings

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


@unittest.skipUnless(_PORT, 'requires an explicit disposable loopback OpenSearch port')
class LiveOpenSearchAuthorityTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        self.index = 'palimpsest-contract-' + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', self.index, 2)
        root = self.backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        template = '/_index_template/' + self.index
        self.addCleanup(self.backend._request, 'DELETE', template, root=True, allow_not_found=True)
        result = self.backend._request('PUT', template, {
            'index_patterns': [self.index],
            'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)
        self.assertIs(result.get('acknowledged'), True)
        self.addCleanup(self.backend._request, 'DELETE', '', allow_not_found=True)
        self.sqlite = patch('sqlite3.connect', side_effect=AssertionError('authority must not open SQLite'))
        self.sqlite.start()
        self.addCleanup(self.sqlite.stop)
        self.store = self.open_store()
        self.store.initialize()

    def open_store(self):
        return OpenSearchAuthority(
            self.backend, Embeddings(), 'contract-test', 'synthetic-fixtures',
            operational=self._testMethodName in {
                'test_operational_records_are_recalled_but_excluded_from_prefetch',
                'test_json_health_verifies_live_schema_with_fresh_credentials',
            })

    def test_opt_in_typo_prefers_exact_then_finds_single_edit(self):
        query = 'Cedar bakcup'
        policy = {'terms': ['bakcup']}
        good = self.store.remember('Cedar backup uses SQLite', 'fixture')['id']
        self.store.remember('Willow backup uses SQLite', 'fixture')
        self.store.remember('Cedar buckup uses SQLite', 'fixture')
        self.store.remember('Cedar bakcup is not effective yet', 'fixture', t_valid='2999-01-01T00:00:00Z')
        rows = self.store._search_typo_current(query, policy)
        self.assertEqual([(r['id'], r['retrieval_method']) for r in rows], [(good, 'bounded-typo-fallback')])
        exact = self.store.remember('Cedar bakcup uses SQLite', 'fixture')['id']
        rows = self.store._search_typo_current(query, policy)
        self.assertEqual([(r['id'], r['retrieval_method']) for r in rows], [(exact, 'exact')])
        request = self.backend._request
        changed = False

        def withdraw_after_admission(method, path, body=None, **kwargs):
            nonlocal changed
            response = request(method, path, body, **kwargs)
            if not changed and path.startswith('/_mget?realtime=true'):
                self.assertEqual([doc['_id'] for doc in response['docs']], [exact])
                changed = True
                self.store.forget(exact, 1)
            return response

        with patch.object(self.backend, '_request', side_effect=withdraw_after_admission):
            rows = self.store._search_typo_current(query, policy)
        self.assertTrue(changed)
        self.assertEqual([(r['id'], r['retrieval_method']) for r in rows], [(good, 'bounded-typo-fallback')])

    def test_opt_in_typo_supports_long_selected_terms_without_clause_overflow(self):
        for length in (19, 20, 24):
            with self.subTest(length=length):
                word = 'a' * length
                variant = word[:-1] + 'b'
                record = self.store.remember(f'Cedar {variant}', 'fixture')['id']
                self.store.remember(f'Willow {variant}', 'fixture')
                rows = self.store._search_typo_current(f'Cedar {word}', {'terms': [word]})
                self.assertEqual([(r['id'], r['retrieval_method']) for r in rows],
                                 [(record, 'bounded-typo-fallback')])
                self.store.forget(record, 1)

    def test_live_mcp_typo_policy_reaches_native_authority(self):
        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )
        from tests.test_opensearch_relationship_mcp import (
            _READ,
            _TOOL,
            _WRITE,
            _client,
            _payload,
            _recall,
            _tools,
        )

        query = 'Cedar bakcup'
        policy = {'terms': ['bakcup']}
        eligible = self.store.remember('Cedar backup uses SQLite', 'fixture')['id']
        self.store.remember('Willow backup uses SQLite', 'fixture')
        credentials = AuthorityCredentials(_READ, _WRITE, self.store.workspace)
        app = create_authority_app(self.store, credentials, enable_native_typo_recall=True)

        with _client(app) as client:
            self.assertIn('typo_policy', _tools(client)[_TOOL]['inputSchema']['properties'])

            def recall(selected, **options):
                response = _recall(client, selected, **options)
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()['result']
                self.assertFalse(result.get('isError'), result)
                return _payload(result)

            self.assertEqual(recall('Cedar backup', typo_policy=None), recall('Cedar backup'))
            fallback = recall(query, typo_policy=policy)
            self.assertEqual(fallback['retrieval_status'], 'supported')
            self.assertEqual([(r['id'], r['retrieval_method']) for r in fallback['results']],
                             [(eligible, 'bounded-typo-fallback')])
            exact = self.store.remember('Cedar bakcup uses SQLite', 'fixture')['id']
            self.assertEqual([(r['id'], r['retrieval_method']) for r in recall(query, typo_policy=policy)['results']],
                             [(exact, 'exact')])
            self.store.forget(exact, 1)
            self.store.forget(eligible, 1)
            empty = recall(query, typo_policy=policy)
            self.assertEqual((empty['results'], empty['retrieval_status'], empty['abstention_reason']),
                             ([], 'insufficient_evidence', 'no_eligible_evidence'))

        with _client(create_authority_app(self.store, credentials)) as client:
            self.assertNotIn('typo_policy', _tools(client)[_TOOL]['inputSchema']['properties'])
            response = _recall(client, query, typo_policy=policy)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIs(response.json()['result']['isError'], True)

    def test_live_temporal_verb_inflection_preserves_revision_and_typo_boundaries(self):
        old_content = 'Cedar probe enters from the left edge.'
        new_content = 'Cedar probe enters from the right edge.'
        query = 'From which edge does Cedar probe enter?'
        old = self.store.remember(old_content, 'fixture', t_valid='2000-01-01T00:00:00Z')
        current = self.store.correct(old['id'], new_content, 'fixture', old['revision'],
                                     t_valid='2010-01-01T00:00:00Z')
        for options, expected, content in (
            ({}, current, new_content),
            ({'as_of': '2005-01-01T00:00:00Z'}, old, old_content),
            ({'as_of': '2010-01-01T00:00:00Z'}, current, new_content),
            ({'overlap_start': '2000-01-01T00:00:00Z', 'overlap_end': '2010-01-01T00:00:00Z'},
             old, old_content),
        ):
            with self.subTest(options=options):
                def search(text):
                    return self.store.search(text, as_of=options.get('as_of'),
                                             overlap_start=options.get('overlap_start'),
                                             overlap_end=options.get('overlap_end'))

                rows = search(query)
                self.assertEqual([(r['id'], r['revision'], r['content']) for r in rows],
                                 [(expected['id'], expected['revision'], content)])
                self.assertEqual(search(query + ' Height above deck?'), [])

        # Ordinary equivalence cannot turn a typo-policy fallback into an exact hit.
        rows = self.store._search_typo_current('Cedar probe enter', {'terms': ['enter']})
        self.assertEqual([(r['id'], r['revision'], r['retrieval_method']) for r in rows],
                         [(current['id'], current['revision'], 'bounded-typo-fallback')])

    def test_json_health_verifies_live_schema_with_fresh_credentials(self):
        import asyncio

        import httpx

        from adapters.opensearch_json import create_app
        from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
        from palimpsest.opensearch_service import OpenSearchService

        cluster_id = self.backend._request('GET', '/', root=True)['cluster_uuid']
        index = 'palimpsest-json-health-credentials-' + uuid.uuid4().hex
        backend = NativeOpenSearchVectorStore(self.backend.base_url, index, 2)
        registry = OpenSearchCredentialRegistry(backend, self.store.namespace, self.store.workspace)
        self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)
        index_id = None

        def cleanup():
            self.assertEqual(backend._request('GET', '/', root=True)['cluster_uuid'], cluster_id)
            result = backend._request('GET', '', allow_not_found=True)
            if result.get('status') == 404:
                return
            # If setup stopped before pinning, require the exact scoped mapping
            # on the randomly named fixture proven absent before creation.
            actual_id = registry._check_index(result)
            if index_id is not None:
                self.assertEqual(actual_id, index_id)
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertEqual(backend._request('GET', '', allow_not_found=True)['status'], 404)

        self.addCleanup(cleanup)
        # Registry writes require all configured shard copies to be active.
        self.assertIs(backend._request('PUT', '', {
            'settings': {'index': {'knn': True, 'knn.derived_source.enabled': False, 'number_of_replicas': 0}},
            'mappings': registry._mapping(),
        })['acknowledged'], True)
        registry.initialize()
        index_id = registry._check_index(backend._request('GET', ''))
        registry.provision('control', 'fixture', self.store.workspace, 'admin', token='fixture-admin')
        admin = registry.authenticate('fixture-admin')
        credential = registry.provision('json-reader', 'fixture', self.store.workspace,
                                        'agent', token='fixture-json-reader')
        service = OpenSearchService(self.store)
        body = {'operation': 'health', 'args': {}}
        headers = {'Authorization': 'Bearer fixture-json-reader'}
        app = create_app(service, registry)

        async def verify_dispatch():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
                response = await client.post('/v1/dispatch', json=body, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {'result': {
                    'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                    'authoritative': True, 'schema': 'palimpsest-authority-v2',
                    'namespace': self.store.namespace, 'workspace': self.store.workspace,
                    'embedding_dimension': 2, 'credential_role': 'read',
                }})
                self.assertEqual((await client.post('/v1/dispatch', json=body)).status_code, 401)
                registry.revoke(credential['credential_id'], actor=admin)
                revoked = await client.post('/v1/dispatch', json=body, headers=headers)
                self.assertEqual((revoked.status_code, revoked.headers['WWW-Authenticate']), (401, 'Bearer'))
                self.assertNotIn('result', revoked.json())

        asyncio.run(verify_dispatch())

    def test_write_readback_search_and_forget(self):
        content = 'Copper Orchid is a synthetic project.'
        record = self.store.remember(content, 'synthetic', request_id='initial-create')
        ident = record['id']
        reopened = self.open_store()
        self.assertEqual(reopened.remember(content, 'synthetic', request_id='initial-create'), record)
        persisted = self.backend._request('GET', '/_doc/' + ident)['_source']
        self.assertEqual(persisted['content'], content)
        self.assertEqual(persisted['vector'], [1.0, 0.0])
        self.assertEqual(reopened.inspect(ident)['content'], content)
        self.assertEqual(reopened.browse()['results'][0]['id'], ident)
        matches = reopened.search('Copper Orchid', 3)
        self.assertEqual([match['id'] for match in matches], [ident])
        self.assertGreater(matches[0]['embedding_score'], 0)
        self.assertGreater(matches[0]['bsc_similarity'], 0)
        self.assertEqual(reopened.forget(ident, 1)['revision'], 2)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.open_store().inspect(ident)
        self.assertEqual(reopened.search('Copper Orchid', 3), [])
        tombstone = self.backend._request('GET', '/_doc/' + ident)['_source']
        self.assertEqual(set(tombstone), {'namespace', 'workspace', 'state', 'revision', 'updated_at'})
        self.assertNotIn(content, json.dumps(tombstone))

    def test_discourse_wrapper_preserves_live_revision_and_predicate(self):
        old = self.store.remember('Mira owns Juniper-X9', 'synthetic', t_valid='2000-01-01T00:00:00Z')
        new = self.store.correct(old['id'], 'Lina owns Juniper-X9', 'synthetic', old['revision'],
                                 t_valid='2001-01-01T00:00:00Z')
        literal = 'Who owns Juniper-X9?'
        wrapped = 'Can you tell me ' + literal
        for as_of, row in ((None, new), ('2000-06-01T00:00:00Z', old)):
            with self.subTest(as_of=as_of):
                expected = [(row['id'], row['revision'], row['content'])]
                matches = self.store.search(literal, as_of=as_of)
                self.assertEqual([(hit['id'], hit['revision'], hit['content']) for hit in matches], expected)
                matches = self.store.search(wrapped, as_of=as_of)
                self.assertEqual([(hit['id'], hit['revision'], hit['content']) for hit in matches], expected)
                self.assertEqual(self.store.search('Can you tell me who owns Juniper-X8?', as_of=as_of), [])

    def test_current_recall_excludes_canary_without_starving_eligible_hit(self):
        canaries = [self.store.remember(f'Copper Orchid exact probe {i}.', 'canary') for i in range(5)]
        reopened = self.open_store()
        with self.subTest(dataset='canary only'):
            self.assertEqual(reopened.search('Copper Orchid', 5), [])
        eligible = self.store.remember('Copper Orchid ordinary fixture.', 'canary-control')
        for prefetch in (False, True):
            with self.subTest(prefetch=prefetch):
                self.assertEqual([row['id'] for row in reopened.search('Copper Orchid', 1, prefetch=prefetch)],
                                 [eligible['id']])
        self.assertEqual(reopened.inspect(canaries[0]['id'])['source'], 'canary')

    def test_operational_records_are_recalled_but_excluded_from_prefetch(self):
        content = 'Copper Orchid operational recovery procedure.'
        operational = [self.store.remember(content, f'ops-{i}', category='operational') for i in range(4)]
        eligible = self.store.remember('Copper Orchid durable note.', 'synthetic')
        reopened = self.open_store()
        expected = {record['id']: 'operational' for record in operational}
        expected[eligible['id']] = 'general'
        self.assertEqual({row['id']: row['category'] for row in reopened.search('Copper Orchid', len(expected))},
                         expected)
        self.assertEqual([row['id'] for row in reopened.search('Copper Orchid', 1, prefetch=True)],
                         [eligible['id']])

    def test_live_retention_expiry_preview_and_cas_tombstone(self):
        record = self.store.remember('Copper Orchid retention fixture.', 'synthetic',
                                     request_id='retention-live-create')
        self.store.set_retention(record['id'], '2020-01-01T00:00:00Z', expected_revision=1)
        preview = self.store.retention_preview('2021-01-01T00:00:00Z')
        self.assertEqual(preview['counts']['eligible'], 1)
        result = self.store.retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True, 'retention-live-apply')
        self.assertEqual(result['counts']['tombstoned'], 1)
        tombstone = self.backend._request('GET', '/_doc/' + record['id'])['_source']
        self.assertEqual(tombstone['state'], 'expired')
        self.assertEqual(set(tombstone), {'namespace', 'workspace', 'state', 'revision',
                                         'updated_at', 'expires_at', 'retention_request_id', 'retention_receipt'})
        self.assertEqual(self.store.retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'retention-live-apply'), result)

    def test_two_writers_cannot_both_replace_the_same_revision(self):
        ident = self.store.remember('Copper Orchid starts here.', 'synthetic')['id']
        ready = Barrier(2)

        def attempt(text):
            store = self.open_store()
            write = store._write

            def synced_write(*args, **kwargs):
                ready.wait(timeout=10)
                return write(*args, **kwargs)

            with patch.object(store, '_write', side_effect=synced_write):
                try:
                    return store.correct(ident, text, 'synthetic-correction', 1)
                except WriteConflict:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            competing = ['Copper Orchid correction A', 'Copper Orchid correction B']
            winners = [record for record in pool.map(attempt, competing) if record is not None]
        self.assertEqual(len(winners), 1)
        persisted = self.open_store().inspect(ident)
        self.assertEqual(persisted['revision'], 2)
        self.assertEqual(persisted['content'], winners[0]['content'])
        self.assertIn(persisted['content'], competing)

    def test_live_mcp_correction_history_is_revoked_at_expiry(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import (
            AuthorityCredentials,
            create_authority_app,
        )

        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(self.store, AuthorityCredentials(reader, writer, self.store.workspace))
        ident = self.store.remember('Copper Orchid before correction.', 'synthetic')['id']
        correction = (ident, 'Copper Orchid after correction.', 'synthetic-update', 1)
        changed = self.store.correct(*correction, actor='fixture-writer', request_id='fixture-retry')
        self.assertEqual(self.open_store().correct(*correction, actor='fixture-writer', request_id='fixture-retry'), changed)
        with self.assertRaises(WriteConflict):
            self.open_store().correct(*correction, actor='different-writer', request_id='fixture-retry')

        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 45100)) as client:
            def call(name, token):
                headers = {'Accept': 'application/json, text/event-stream'}
                if token is not None:
                    headers['Authorization'] = 'Bearer ' + token
                return client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': name, 'arguments': {'id': ident}}})

            self.assertEqual(call('memory_correction_history', None).status_code, 401)
            response = call('memory_correction_history', reader).json()['result']['structuredContent']
            self.assertEqual(response['event_count'], 1)
            self.assertEqual(response['events'][0]['source_ref'], 'synthetic-update')
            self.assertEqual(response['events'][0]['actor'], 'fixture-writer')
            self.assertEqual(response['events'][0]['request_id'], 'fixture-retry')
            self.store.set_retention(ident, '2020-01-01T00:00:00Z', expected_revision=2)
            self.assertEqual(self.backend._request('GET', '/_doc/' + ident)['_source']['state'], 'active')
            for name in ('memory_correction_history', 'memory_inspect'):
                response = call(name, reader).json()['result']
                self.assertTrue(response['isError'])
                self.assertNotIn('Copper Orchid', json.dumps(response))

    def test_retained_revisions_are_inspectable_but_not_searchable_and_forget_removes_them(self):
        original = 'Copper Orchid was paused.'
        record = self.store.remember(original, 'synthetic')
        ident = record['id']
        self.store.correct(ident, 'Steel Otter is cleared.', 'synthetic-correction', 1)
        reopened = self.open_store()
        row = reopened.inspect(ident)
        self.assertEqual(row['content'], 'Steel Otter is cleared.')
        self.assertEqual([(r['revision'], r['content']) for r in row['history']], [(1, original)])
        self.assertEqual(reopened.search('Copper Orchid'), [])
        self.assertNotIn('history', reopened.search('Steel Otter')[0])
        self.assertNotIn('history', reopened.browse()['results'][0])
        reopened.forget(ident, 2)
        stored = self.backend._request('GET', '/_doc/' + ident)['_source']
        self.assertNotIn('history', stored)
        self.assertNotIn('correction_events', stored)
        self.assertNotIn('content', stored)
