"""Temporal recall contract and SQLite interval parity for OpenSearch authority."""
import hashlib
import os
import sqlite3
import unittest
import uuid
from copy import deepcopy
from unittest.mock import patch

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_revision import select_retained_revision
from palimpsest.retrieval import query_support_decision
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


def check_temporal_canary_boundary(case):
    first = '2026-01-01T00:00:00Z'
    correction = '2026-02-01T00:00:00Z'
    text = 'Copper Orchid exact source boundary'
    digest = hashlib.sha256(text.encode()).hexdigest()
    hidden_first = case.store.remember(text, 'canary', t_valid=first)
    case.store.correct(hidden_first['id'], text, 'fixture', 1, t_valid=correction)
    hidden_last = case.store.remember(text, 'fixture', t_valid=first)
    case.store.correct(hidden_last['id'], text, 'canary', 1, t_valid=correction)
    for selectors, visible, hidden in (
            ({'as_of': first}, (hidden_last['id'], 1), (hidden_first['id'], 1)),
            ({'overlap_end': correction}, (hidden_last['id'], 1), (hidden_first['id'], 1)),
            ({'as_of': correction}, (hidden_first['id'], 2), (hidden_last['id'], 2)),
            ({'overlap_start': correction}, (hidden_first['id'], 2), (hidden_last['id'], 2))):
        with case.subTest(selectors=selectors):
            case.assertTrue(case.store._revalidate_temporal_revision(*visible, digest, **selectors))
            case.assertEqual([(row['id'], row['revision']) for row in case.store.search(text, **selectors)],
                             [visible])
            case.assertFalse(case.store._revalidate_temporal_revision(*hidden, digest, **selectors))


def check_discovered_retained_phrase_below_vector_threshold(case):
    from palimpsest.embedding_provider import EmbeddingBatch

    class OrthogonalEmbeddings(Embeddings):
        def embed(self, texts):
            return EmbeddingBatch(self.model_id, 2, tuple(
                (1., 0.) if text.startswith('Saffron Finch') and 'binder' not in text else (0., 1.)
                for text in texts))

    case.store.embedder = OrthogonalEmbeddings()
    query = 'Saffron Finch'
    first = '2026-01-01T00:00:00Z'
    correction = '2026-02-01T00:00:00Z'
    old_text = 'Saffron Finch calibration binder'
    old = case.store.remember(old_text, 'fixture', t_valid=first)
    case.store.correct(old['id'], 'Juniper current binder', 'corrected', 1, t_valid=correction)
    lookalike = case.store.remember('Finch Saffron other binder', 'fixture', t_valid=first)
    case.store.correct(lookalike['id'], 'Other current binder', 'corrected', 1, t_valid=correction)
    for point, end in ((first, None), (None, correction)):
        with case.subTest(point=point, end=end):
            rows = case.store.search(query, as_of=point, overlap_end=end)
            case.assertEqual([(r['id'], r['revision'], r['content']) for r in rows], [(old['id'], 1, old_text)])
            case.assertEqual(rows[0]['embedding_score'], 0.0)
            case.assertEqual(rows[0]['retrieval_method'], 'opensearch-temporal-revision-phrase-v1')
            case.assertEqual(case.store.search(query + ' encryption', as_of=point, overlap_end=end), [])
    case.assertEqual(case.store.search(query, as_of=correction), [])


class OpenSearchAuthorityTemporalTests(unittest.TestCase):
    def test_historical_lexical_layout_fences_old_writers_and_binds_projection(self):
        store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default', historical_lexical=True)
        with self.assertRaises(ValueError):
            store.verify()
        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, self.provider, 'vm', 'default', historical_lexical=True)
        store.initialize()
        old = store.remember('Copper Orchid former charter', 'fixture', t_valid='2026-01-01T00:00:00Z')
        new = store.correct(old['id'], 'New charter', 'fixture', 1, t_valid='2026-02-01T00:00:00Z')
        document = backend.documents[new['id']]
        self.assertEqual(document['_source']['temporal_history'][0]['content'], old['content'])
        legacy = OpenSearchAuthority(backend, self.provider, 'vm', 'default')
        with self.assertRaises(ValueError):
            legacy.correct(new['id'], 'Another charter', 'fixture', 2)
        snapshot = document['_source']['temporal_history'][0]
        for key, invalid in (('content', 'unbound projection'), ('is_canary', True), ('is_canary', 0),
                             ('start_us', snapshot['start_us'] + 1), ('end_us', str(snapshot['end_us']))):
            with self.subTest(field=key, invalid=invalid):
                damaged = deepcopy(document)
                damaged['_source']['temporal_history'][0][key] = invalid
                with patch.dict(backend.documents, {new['id']: damaged}):
                    with self.assertRaisesRegex(RuntimeError, 'invalid OpenSearch authority readback'):
                        store.inspect(new['id'])
        self.assertEqual(store.inspect(new['id'])['revision'], 2)

    def test_discovered_retained_phrase_below_vector_threshold(self):
        check_discovered_retained_phrase_below_vector_threshold(self)

    def test_temporal_recall_excludes_canary_by_exact_revision(self):
        check_temporal_canary_boundary(self)

    def test_temporal_prefetch_excludes_operational_but_ordinary_recall_includes_it(self):
        backend = OpenSearchFixture()
        store = OpenSearchAuthority(backend, self.provider, 'vm', 'default', operational=True)
        store.initialize()
        first = '2026-01-01T00:00:00Z'
        correction = '2026-02-01T00:00:00Z'
        text = 'Copper Orchid operational boundary'
        old = store.remember(text, 'fixture', category='operational', t_valid=first)
        store.correct(old['id'], text, 'corrected', 1, t_valid=correction)
        control = store.remember(text, 'ordinary', t_valid=first)
        for point, start, end, revision in ((first, None, None, 1), (None, None, correction, 1),
                                             (correction, None, None, 2), (None, correction, None, 2)):
            with self.subTest(point=point, start=start, end=end):
                def rows(prefetch):
                    return {(row['id'], row['revision']) for row in store.search(
                        text, prefetch=prefetch, as_of=point, overlap_start=start, overlap_end=end)}
                self.assertEqual(rows(False), {(old['id'], revision), (control['id'], 1)})
                self.assertEqual(rows(True), {(control['id'], 1)})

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
    def test_historical_phrase_hit_is_rechecked_after_forget(self):
        first, boundary = '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z'
        query = 'Copper Orchid historical delivery'
        withdrawn = self.store.remember(query + ' withdrawn', 'fixture', t_valid=first)
        tip = self.store.correct(withdrawn['id'], 'Revised withdrawn record', 'fixture', 1, t_valid=boundary)
        control = self.store.remember(query + ' control', 'fixture', t_valid=first)
        self.store.correct(control['id'], 'Revised control record', 'fixture', 1, t_valid=boundary)
        expected = {(withdrawn['id'], 1), (control['id'], 1)}
        self.assertEqual({(row['id'], row['revision']) for row in self.store.search(query, as_of=first)}, expected)

        original = self.store._hits
        delivered = []

        def forget_after_discovery(body, size, **kwargs):
            hits = original(body, size, **kwargs)
            if 'match_phrase' in repr(body):
                self.assertEqual(set(hits), {withdrawn['id'], control['id']})
                self.store.forget(withdrawn['id'], tip['revision'])
                delivered.extend(hits)
            return hits

        with patch.object(self.store, '_hits', side_effect=forget_after_discovery):
            result = self.store.search(query, as_of=first)
        self.assertCountEqual(delivered, [withdrawn['id'], control['id']])
        self.assertEqual([(row['id'], row['revision']) for row in result], [(control['id'], 1)])
        self.assertEqual([(row['id'], row['revision']) for row in self.store.search(query, as_of=first)],
                         [(control['id'], 1)])

    def test_historical_phrase_candidates_exclude_canary_revision_before_limit(self):
        before, boundary = '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z'
        text = 'Copper Orchid phrase probe'
        visible = self.store.remember(text, 'fixture', t_valid=before)
        self.store.correct(visible['id'], 'ordinary replacement', 'canary', 1, t_valid=boundary)
        for slot in range(4):
            hidden = self.store.remember(text, 'canary', request_id=f'probe-{slot}', t_valid=before)
            self.store.correct(hidden['id'], f'ordinary replacement {slot}', 'fixture', 1, t_valid=boundary)
        hit_search = self.store._hits
        lexical_ids = []

        def record_hits(query, size, **kwargs):
            hits = hit_search(query, size, **kwargs)
            if 'match_phrase' in repr(query):
                lexical_ids.extend(hits)
            return hits

        with patch.object(self.store, '_hits', side_effect=record_hits):
            rows = self.store.search(text, limit=1, as_of=before)
        self.assertEqual(lexical_ids, [visible['id']], 'canary revision consumed a phrase candidate slot')
        self.assertEqual([(r['id'], r['revision']) for r in rows], [(visible['id'], 1)])

    def test_historical_lexical_candidate_window_respects_exact_revision_time(self):
        from palimpsest.embedding_provider import EmbeddingBatch

        class Orthogonal(Embeddings):
            def embed(self, texts):
                return EmbeddingBatch(self.model_id, 2, tuple(
                    (1., 0.) if text == 'Saffron Finch binder' or 'current' in text
                    else (0., 1.) for text in texts))

        self.store.embedder = Orthogonal()
        before = '2026-01-01T00:00:00.000001Z'
        instant = '2026-01-01T00:00:00.000002Z'
        after = '2026-01-01T00:00:00.000003Z'
        exact = 'Saffron Finch binder'
        expected = self.store.remember(exact + ' with longer relevant notes', 'fixture', t_valid=before)
        self.store.correct(expected['id'], 'Different closing binder', 'fixture', 1, t_valid=after)
        for slot in range(5):
            wrong = self.store.remember(' '.join([exact] * 16), f'expired-{slot}', t_valid=before)
            self.store.correct(wrong['id'], f'Different current note {slot}', 'fixture', 1, t_valid=instant)
            late = self.store.remember(' '.join([exact] * 16), f'future-{slot}', t_valid=after)
            self.store.correct(late['id'], f'Another current note {slot}', 'fixture', 1,
                               t_valid='2026-02-01T00:00:00Z')
        request = self.store._hits
        empty = self.store.remember(exact, 'fixture', t_valid=instant)
        self.store.correct(empty['id'], 'Empty interval replacement', 'fixture', 1, t_valid=instant)
        retained = select_retained_revision(self.store, empty['id'], 1)
        self.assertEqual(retained['revision'], 1)
        for point, start, end in ((instant, None, None), (None, instant, after)):
            lexical_ids = []

            def inspect_window(query, size, **kwargs):
                hits = request(query, size, **kwargs)
                if 'match_phrase' in repr(query):
                    lexical_ids.extend(hits)
                return hits

            with (self.subTest(point=point, start=start, end=end),
                  patch.object(self.store, '_hits', side_effect=inspect_window)):
                rows = self.store.search(exact, limit=1, as_of=point, overlap_start=start, overlap_end=end)
                self.assertEqual(lexical_ids, [expected['id']], 'wrong-time revisions entered phrase window')
                self.assertEqual([(row['id'], row['revision']) for row in rows], [(expected['id'], 1)])

    def test_historical_lexical_discovers_revision_outside_semantic_window(self):
        from palimpsest.embedding_provider import EmbeddingBatch

        class Orthogonal(Embeddings):
            def embed(self, texts):
                return EmbeddingBatch(self.model_id, 2, tuple(
                    (0., 1.) if 'binder' in text else (1., 0.) for text in texts))

        self.store.embedder = Orthogonal()
        first, boundary = '2026-01-01T00:00:00Z', '2026-02-01T00:00:00Z'
        old = self.store.remember('Saffron Finch calibration binder', 'fixture', t_valid=first)
        self.store.correct(old['id'], 'Juniper current binder', 'fixture', 1, t_valid=boundary)
        for n in range(6):
            decoy = self.store.remember(f'Completely different lure {n}', 'fixture', t_valid=first)
            self.store.correct(decoy['id'], f'No matching words {n}', 'fixture', 1, t_valid=boundary)
        hits = self.store._hits
        for point, end in ((first, None), (None, boundary)):
            with self.subTest(point=point, end=end), patch.object(self.store, '_hits', wraps=hits) as channels:
                rows = self.store.search('Saffron Finch', limit=1, as_of=point, overlap_end=end)
                self.assertEqual([(row['id'], row['revision']) for row in rows], [(old['id'], 1)])
                self.assertEqual(rows[0]['retrieval_method'], 'opensearch-temporal-revision-phrase-v1')
                self.assertEqual(channels.call_count, 3)
        self.assertEqual(self.store.search('Saffron Finch encryption', as_of=first), [])
        self.assertEqual(self.store.search('Saffron Finch', as_of=boundary), [])

    def test_discovered_retained_phrase_below_vector_threshold(self):
        check_discovered_retained_phrase_below_vector_threshold(self)

    def test_temporal_prefetch_filters_categories_before_candidate_limit(self):
        from palimpsest.embedding_provider import EmbeddingBatch

        class WindowEmbeddings(Embeddings):
            def embed(self, texts):
                return EmbeddingBatch(self.model_id, 2, tuple(
                    (.8, .6) if 'retained' in text else (1., 0.) if 'Copper Orchid' in text else (0., 1.)
                    for text in texts))

        self.store.embedder = WindowEmbeddings()
        start = '2026-01-01T00:00:00Z'
        correction = '2026-02-01T00:00:00Z'
        saved = self.store.remember('Copper Orchid retained charter', 'fixture', t_valid=start)
        self.store.correct(saved['id'], 'Juniper current charter', 'corrected', 1, t_valid=correction)
        ineligible = set()
        for slot in range(6):
            row = self.store.remember(f'Copper Orchid operational procedure {slot}', 'fixture',
                                      category='operational', t_valid=start)
            ineligible.add(row['id'])
        for point, end in ((start, None), (None, correction)):
            with self.subTest(point=point, end=end):
                ordinary = self.store.search('Copper Orchid', limit=1, as_of=point, overlap_end=end)
                self.assertEqual(len(ordinary), 1)
                self.assertIn(ordinary[0]['id'], ineligible)
                prefetched = self.store.search('Copper Orchid', limit=1, prefetch=True, as_of=point, overlap_end=end)
                self.assertEqual([(item['id'], item['revision']) for item in prefetched], [(saved['id'], 1)])

    def test_temporal_recall_excludes_canary_by_exact_revision(self):
        check_temporal_canary_boundary(self)

    def test_authenticated_temporal_prefetch_withholds_operational_and_canary_revisions(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.authority_client import AuthorityClient
        from tests.test_authority_client import native_authority_listener

        first = '2026-01-01T00:00:00Z'
        correction = '2026-02-01T00:00:00Z'
        text = 'Copper Orchid authenticated temporal boundary'
        ordinary = self.store.remember(text, 'fixture', t_valid=first)
        operational = self.store.remember(text, 'ops', category='operational', t_valid=first)
        self.store.correct(operational['id'], text, 'reviewed', 1, t_valid=correction)
        canary = self.store.remember(text, 'canary', t_valid=first)
        self.store.correct(canary['id'], text, 'fixture', 1, t_valid=correction)
        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(self.store, AuthorityCredentials(reader, writer, self.store.workspace))
        with native_authority_listener(app, uvicorn) as url:
            client = AuthorityClient(url, self.store.namespace, self.store.workspace, reader)
            expected = {(ordinary['id'], 1), (operational['id'], 1)}
            for point, end in ((first, None), (None, correction)):
                with self.subTest(point=point, end=end):
                    for prefetch in (False, True):
                        packet = client.search_hybrid(text, as_of=point, overlap_end=end, prefetch=prefetch)
                        self.assertEqual(packet['retrieval_status'], 'supported')
                        self.assertEqual({(row['id'], row['revision']) for row in packet['results']},
                                         {(ordinary['id'], 1)} if prefetch else expected)
                        self.assertNotIn('source_provenance', packet)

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
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'temporal-test', 'synthetic',
            operational=self._testMethodName in {
                'test_authenticated_temporal_prefetch_withholds_operational_and_canary_revisions',
                'test_temporal_prefetch_filters_categories_before_candidate_limit',
            }, historical_lexical=self._testMethodName in {
                'test_historical_lexical_discovers_revision_outside_semantic_window',
                'test_historical_lexical_candidate_window_respects_exact_revision_time',
                'test_historical_phrase_candidates_exclude_canary_revision_before_limit',
                'test_historical_phrase_hit_is_rechecked_after_forget',
            })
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
