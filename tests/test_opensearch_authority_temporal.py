"""Temporal recall contract and SQLite interval parity for OpenSearch authority."""
import os
import sqlite3
import unittest
import uuid
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class OpenSearchAuthorityTemporalTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()

    def test_point_in_time_and_half_open_interval_recall_use_revision_vectors(self):
        original = self.store.remember(
            'Copper Orchid project charter', 'test', request_id='temporal-charter',
            t_valid='2026-01-01T00:00:00Z')
        ident = original['id']
        self.store.correct(ident, 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        stored = self.backend.documents[ident]['_source']
        self.assertEqual(stored['temporal_history'][0]['vector'], [1.0, 0.0])
        self.assertEqual(stored['temporal_history'][0]['revision'], 1)

        self.assertEqual([r['content'] for r in self.store.search(
            'Copper Orchid project charter', as_of='2026-01-15T00:00:00Z')],
            ['Copper Orchid project charter'])
        boundary = self.store.search(
            'Silver Orchid project charter', as_of='2026-02-01T00:00:00Z')
        self.assertEqual([r['revision'] for r in boundary], [2])
        self.assertEqual(boundary[0]['content'], 'Silver Orchid project charter')
        self.assertEqual(self.store.search('Copper Orchid project charter', as_of='2026-02-01T00:00:00Z'), [])
        self.assertEqual([r['content'] for r in self.store.search(
            'Copper Orchid project charter', overlap_end='2026-02-01T00:00:00Z')],
            ['Copper Orchid project charter'])
        self.assertEqual([r['content'] for r in self.store.search(
            'Silver Orchid project charter', overlap_start='2026-02-01T00:00:00Z')],
            ['Silver Orchid project charter'])

    def test_creation_retry_binds_explicit_validity(self):
        kwargs = dict(request_id='create-temporal', t_valid='2026-01-01T00:00:00Z')
        created = self.store.remember('Copper Orchid', 'test', **kwargs)
        self.assertEqual(self.store.remember('Copper Orchid', 'test', **kwargs), created)
        with self.assertRaisesRegex(ValueError, 'request id is already bound'):
            self.store.remember('Copper Orchid', 'test', request_id=kwargs['request_id'],
                                t_valid='2026-02-01T00:00:00Z')

    def test_correcting_a_legacy_record_does_not_invent_older_validity(self):
        created = self.store.remember('Copper Orchid was paused', 'test')
        ident = created['id']
        persisted = self.backend.documents[ident]['_source']
        persisted.pop('valid_from')
        persisted.pop('valid_to')
        self.store.correct(ident, 'Steel Otter is active', 'test', 1,
                           t_valid='2026-02-01T00:00:00Z')
        self.assertEqual(self.store.inspect(ident)['history'][0]['content'], created['content'])
        self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])
        self.assertEqual(self.store.search('Steel Otter', as_of='2026-02-01T00:00:00Z')[0]['revision'], 2)

    def test_temporal_revision_eligibility_matches_sqlite_half_open_predicates(self):
        original = self.store.remember('Copper Orchid project charter', 'test',
                                       t_valid='2026-01-01T00:00:00Z')
        self.store.correct(original['id'], 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE revisions(content TEXT, valid_from TEXT, valid_to TEXT)')
            db.executemany('INSERT INTO revisions VALUES(?,?,?)', [
                ('Copper Orchid project charter', '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z'),
                ('Silver Orchid project charter', '2026-02-01T00:00:00Z', None),
            ])
            for point in ('2026-01-31T23:59:59.999999Z', '2026-02-01T00:00:00Z'):
                sqlite_rows = [r[0] for r in db.execute(
                    'SELECT content FROM revisions WHERE valid_from <= ? AND '
                    '(valid_to IS NULL OR valid_to > ?) ORDER BY content', (point, point))]
                authority_rows = [r['content'] for r in self.store.search(
                    'Orchid project charter', as_of=point)]
                self.assertEqual(sorted(authority_rows), sqlite_rows)

    def test_forget_and_stale_candidate_suppress_historical_revisions(self):
        original = self.store.remember('Copper Orchid project charter', 'test',
                                       t_valid='2026-01-01T00:00:00Z')
        ident = original['id']
        self.store.correct(ident, 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        self.backend.stale = [self.backend.documents[ident].copy()]
        self.store.forget(ident, 2)
        self.assertEqual(self.store.search('Copper Orchid project charter',
                                           as_of='2026-01-15T00:00:00Z'), [])

    def test_temporal_arguments_reject_conflicts_and_invalid_intervals(self):
        for args in (
            {'as_of': '2026-01-01T00:00:00Z', 'overlap_start': '2026-01-01T00:00:00Z'},
            {'overlap_start': '2026-02-01T00:00:00Z', 'overlap_end': '2026-01-01T00:00:00Z'},
            {'as_of': '2026-01-01T00:00:00'},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.store.search('charter', **args)


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'),
                     'requires disposable loopback OpenSearch')
class LiveOpenSearchAuthorityTemporalTests(unittest.TestCase):
    def setUp(self):
        port = os.environ['PALIMPSEST_TEST_OPENSEARCH_PORT']
        self.index = 'palimpsest-temporal-' + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(port)}', self.index, 2)
        root = self.backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        template = '/_index_template/' + self.index
        self.addCleanup(self.backend._request, 'DELETE', template, root=True, allow_not_found=True)
        self.backend._request('PUT', template, {
            'index_patterns': [self.index], 'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)
        self.addCleanup(self.backend._request, 'DELETE', '', allow_not_found=True)
        self.sqlite = patch('sqlite3.connect', side_effect=AssertionError('authority must not open SQLite'))
        self.sqlite.start()
        self.addCleanup(self.sqlite.stop)
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'temporal-test', 'synthetic')
        self.store.initialize()

    def test_live_nested_revision_vectors_obey_half_open_boundaries(self):
        record = self.store.remember('Copper Orchid project charter', 'fixture',
                                     t_valid='2026-01-01T00:00:00Z')
        self.store.correct(record['id'], 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        prior = self.store.search('Copper Orchid project charter',
                                  overlap_end='2026-02-01T00:00:00Z')
        self.assertEqual([(r['revision'], r['content']) for r in prior],
                         [(1, 'Copper Orchid project charter')])
        current = self.store.search('Silver Orchid project charter',
                                    as_of='2026-02-01T00:00:00Z')
        self.assertEqual([(r['revision'], r['content']) for r in current],
                         [(2, 'Silver Orchid project charter')])


if __name__ == '__main__':
    unittest.main()
