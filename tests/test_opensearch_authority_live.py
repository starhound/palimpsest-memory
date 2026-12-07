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
            operational=self._testMethodName == 'test_operational_records_are_recalled_but_excluded_from_prefetch')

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
