"""Temporal recall contract and SQLite interval parity for OpenSearch authority."""
import hashlib
import os
import sqlite3
import unittest
import uuid
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_revision import select_retained_revision
from palimpsest.retrieval import query_support_decision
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

    def test_query_wrapper_normalizes_retained_point_and_overlap_channels(self):
        original = self.store.remember('Copper Orchid project charter', 'test',
                                       t_valid='2026-01-01T00:00:00Z')
        self.store.correct(original['id'], 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        query = 'WhAt\tCopper Orchid project charter? '
        for at, end in (('2026-01-15T00:00:00Z', None), (None, '2026-02-01T00:00:00Z')):
            with self.subTest(as_of=at, overlap_end=end):
                expected = self.store.search(query, as_of=at, overlap_end=end)
                self.assertEqual([r['revision'] for r in expected], [1])
                with patch.object(self.provider, 'embed', wraps=self.provider.embed) as embed, \
                        patch.object(self.store, '_hits', wraps=self.store._hits) as hits, \
                        patch('palimpsest.opensearch_authority.query_support_decision', wraps=query_support_decision) as support:
                    self.assertEqual(self.store.search(f'Can you tell me\t{query}', as_of=at, overlap_end=end), expected)
                embed.assert_called_once_with([query])
                self.assertEqual(hits.call_args_list[1].args[0]['bool']['must'][0]['match']['content']['query'], query)
                support.assert_called_once_with(query, [original['content']], ordinary=True)

    def selected_revision(self):
        row = self.store.remember('Copper Orchid project charter', 'test',
                                  t_valid='2026-01-01T00:00:00Z')
        return row['id'], hashlib.sha256(row['content'].encode('utf-8')).hexdigest()

    def test_revalidation_binds_exact_same_content_revision_and_half_open_query(self):
        ident, digest = self.selected_revision()
        boundary = '2026-02-01T00:00:00Z'
        self.store.correct(ident, 'Copper Orchid project charter', 'reviewed', 1,
                           t_valid=boundary)
        check = self.store._revalidate_temporal_revision
        self.assertFalse(check(ident, 1, digest, as_of=boundary))
        self.assertTrue(check(ident, 2, digest, as_of=boundary))
        self.assertTrue(check(ident, 1, digest, overlap_end=boundary))
        self.assertFalse(check(ident, 2, digest, overlap_end=boundary))
        self.assertFalse(check(ident, 1, digest, overlap_start=boundary))
        for revision in (1, 2):
            self.assertTrue(check(ident, revision, digest, overlap_start='2026-01-15T00:00:00Z',
                                  overlap_end='2026-02-15T00:00:00Z'))
        self.assertFalse(check(ident, 3, digest, as_of=boundary))
        self.assertFalse(check(ident, 2, '0' * 64, as_of=boundary))
        self.assertFalse(check(ident, 2, digest))

    def test_malformed_open_historical_revision_is_not_recalled_or_revalidated(self):
        ident, digest = self.selected_revision()
        boundary = '2026-02-01T00:00:00Z'
        self.store.correct(ident, 'Silver Orchid project charter', 'reviewed', 1, t_valid=boundary)
        selected = self.backend.documents[ident]['_source']['temporal_history'][0]
        self.assertEqual(selected['valid_to'], boundary)
        selected['valid_to'] = None
        self.assertFalse(self.store._revalidate_temporal_revision(ident, 1, digest, as_of=boundary))
        self.assertEqual(self.store.search('Copper Orchid project charter', as_of=boundary), [])
        self.assertEqual(self.store.search('Copper Orchid project charter', overlap_end=boundary), [])
        self.assertEqual([r['revision'] for r in self.store.search('Silver Orchid project charter')], [2])

    def test_revalidation_rejects_stale_selection_after_correction(self):
        ident, digest = self.selected_revision()
        point = '2026-03-01T00:00:00Z'
        self.assertEqual([r['revision'] for r in self.store.search('Copper Orchid', as_of=point)], [1])
        self.backend.stale = [self.backend.documents[ident].copy()]
        self.store.correct(ident, 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        self.assertFalse(self.store._revalidate_temporal_revision(ident, 1, digest, as_of=point))

    def test_revalidation_rejects_forgotten_and_expired_parent(self):
        ident, digest = self.selected_revision()
        point = '2026-01-15T00:00:00Z'
        self.store.correct(ident, 'Silver Orchid project charter', 'reviewed', 1,
                           t_valid='2026-02-01T00:00:00Z')
        check = self.store._revalidate_temporal_revision
        self.assertTrue(check(ident, 1, digest, as_of=point))
        self.store.set_retention(ident, '2030-01-01T00:00:00Z', expected_revision=2)
        with patch('palimpsest.opensearch_authority._now', return_value='2030-01-01T00:00:00Z'):
            self.assertFalse(check(ident, 1, digest, as_of=point))
        self.store.forget(ident, self.backend.documents[ident]['_source']['revision'])
        self.assertFalse(check(ident, 1, digest, as_of=point))

    def test_revalidation_rejects_wrong_scope(self):
        ident, digest = self.selected_revision()
        for namespace, workspace in (('other', 'default'), ('vm', 'other')):
            with self.subTest(namespace=namespace, workspace=workspace):
                backend = OpenSearchFixture()
                other = OpenSearchAuthority(backend, self.provider, namespace, workspace)
                other.initialize()
                backend.documents[ident] = self.backend.documents[ident]
                self.assertFalse(other._revalidate_temporal_revision(
                    ident, 1, digest, as_of='2026-01-15T00:00:00Z'))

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

    def test_exact_audit_snapshot_survives_same_instant_correction_but_not_forget(self):
        boundary = '2026-02-01T00:00:00Z'
        text = 'Copper Orchid audit charter'
        ident = self.store.remember(text, 'fixture:first', t_valid=boundary)['id']
        self.store.correct(ident, text, 'fixture:second', 1, t_valid=boundary)
        reader = OpenSearchAuthority(self.backend, Embeddings(), 'temporal-test', 'synthetic')
        closed = select_retained_revision(reader, ident, 1)
        tip = select_retained_revision(reader, ident, 2)
        self.assertEqual((closed['revision'], closed['status'], closed['t_valid'], closed['t_invalid']),
                         (1, 'superseded', boundary, boundary))
        self.assertEqual((tip['revision'], tip['status'], tip['t_invalid']), (2, 'active', None))
        for snapshot in (closed, tip):
            self.assertNotIn('content', snapshot)
            self.assertEqual(snapshot['content_sha256'], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual([row['revision'] for row in reader.search(text, as_of=boundary)], [2])
        self.store.forget(ident, 2)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            select_retained_revision(reader, ident, 1)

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

        ident = record['id']
        check = self.store._revalidate_temporal_revision
        old_digest = hashlib.sha256(prior[0]['content'].encode()).hexdigest()
        new_digest = hashlib.sha256(current[0]['content'].encode()).hexdigest()
        boundary = '2026-02-01T00:00:00Z'
        self.assertTrue(check(ident, 1, old_digest, overlap_end=boundary))
        self.assertFalse(check(ident, 1, old_digest, as_of=boundary))
        self.assertTrue(check(ident, 2, new_digest, as_of=boundary))
        self.assertFalse(check(ident, 2, old_digest, as_of=boundary))
        self.store.forget(ident, 2)
        self.assertFalse(check(ident, 1, old_digest, overlap_end=boundary))
        self.assertFalse(check(ident, 2, new_digest, as_of=boundary))


if __name__ == '__main__':
    unittest.main()
