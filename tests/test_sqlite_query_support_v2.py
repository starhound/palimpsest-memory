"""Synthetic coverage of SQLite's ordinary query-only preparation boundary."""
import json
import unittest
from unittest.mock import patch

from palimpsest import retrieval
from palimpsest import search_pagination as paging
from palimpsest.attribution_key import query_commitment
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests import test_query_support

BARE = 'What is the Quince relay checksum?'
CARRIER = 'CaN\tYOU  TeLL\tme \t' + BARE
AS_OF = '2010-01-01T00:00:00Z'


class SQLiteQuerySupportV2Tests(unittest.TestCase):
    store: Store
    service: Service
    principal: Identity

    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def dispatch(self, operation, **args):
        return self.service.dispatch(operation, args, principal=self.principal)

    def test_strict_ascii_prefix_and_byte_preserved_remainder(self):
        prepare = retrieval.normalize_query_support_input
        for word in ('who', 'whom', 'whose', 'which', 'what', 'where', 'when', 'why', 'how'):
            remainder = word.upper() + '\t  not "MiXeD" /srv/ops.db 2024-06-01  \n'
            with self.subTest(word=word):
                self.assertEqual(prepare('cAN\t yOU TELL\tMe \t' + remainder), remainder)
        for query in (
            ' Can you tell me what Quince', '\nCan you tell me what Quince',
            'Can\nyou tell me what Quince', 'Can you tell me\vwhat Quince',
            'Can\u00a0you tell me what Quince', 'Can you tell me what\u00a0Quince',
            'Can you tell me which\nQuince', 'Can you tell me whİch Quince',
            'Can you tell me whatever Quince', 'Can you tell me what',
            'Can you tell me who? Quince', 'Can you tell me: what Quince',
            'Can you tell me about Quince', 'Report: Can you tell me what Quince',
            '"Can you tell me what Quince"',
        ):
            with self.subTest(query=query):
                self.assertEqual(prepare(query), query)
        self.assertIn('you', retrieval.query_support_tokens(CARRIER))

    def test_ordinary_and_historical_routes_use_full_prepared_support(self):
        old = self.remember('Quince relay checksum is amber.')
        current = self.store.correct(old['id'], 'Quince relay checksum is teal.',
                                     'test:query-support', t_valid='2020-01-01T00:00:00Z')
        routes = {'store.search': self.store.search, 'store.hybrid': self.store.search_hybrid}
        for operation in ('search', 'search_hybrid', 'embedding_search', 'search_page'):
            routes[operation] = lambda q, op=operation, **kw: self.dispatch(op, query=q, **kw)['results']
        for name, route in routes.items():
            for as_of, expected in ((None, current), (AS_OF, old)):
                with self.subTest(route=name, as_of=as_of):
                    rows = route(CARRIER, as_of=as_of)
                    self.assertEqual([r['id'] for r in rows], [expected['id']])
                    self.assertEqual(rows[0]['query_support_version'], 'query-support-v3')
                    self.assertEqual(rows[0]['query_support_evidence_ids'], [expected['id']])
                    self.assertEqual(route(CARRIER + ' signed', as_of=as_of), [])

    def test_overlap_uses_prepared_query_for_exact_historical_result(self):
        old = self.remember('Quince relay checksum is amber.')
        self.store.correct(old['id'], 'Quince relay checksum is teal.',
                           'test:query-support', t_valid='2020-01-01T00:00:00Z')
        for route in (self.store.search, self.store.search_hybrid):
            with self.subTest(route=route.__name__):
                def search(query):
                    return route(query, overlap_start=AS_OF, overlap_end='2020-01-01T00:00:00Z')

                control = search(BARE)
                self.assertEqual([row['content'] for row in control], ['Quince relay checksum is amber.'])
                hits = search(CARRIER)
                fields = ('id', 'content', 'score', 'query_support_version', 'query_support_evidence_ids')
                self.assertEqual([tuple(row[key] for key in fields) for row in hits],
                                 [tuple(row[key] for key in fields) for row in control])
                self.assertEqual(search(CARRIER + ' signed'), [])

    def test_ordinary_hybrid_and_embedding_rerank_use_the_same_query(self):
        self.remember('Quince relay checksum is amber.')
        self.remember('Quince relay checksum is teal.')
        for operation, score_field in (('search_hybrid', 'bsc_similarity'), ('embedding_search', 'embedding_score')):
            with self.subTest(operation=operation):
                bare = self.dispatch(operation, query=BARE)['results']
                wrapped = self.dispatch(operation, query=CARRIER)['results']
                self.assertEqual(len(bare), 2)
                self.assertEqual([(r['id'], r[score_field]) for r in wrapped],
                                 [(r['id'], r[score_field]) for r in bare])

    def test_advertised_subject_is_selectable_using_original_wrapped_query(self):
        fact = self.remember('Vega station owner is Mira', entities=['Vega', 'Mira'])
        self.remember('Orion server owner is Mira', entities=['Orion', 'Mira'])
        raw = 'Can you tell me who owns Mira?'
        advertised = self.store.search(raw, resolve=False)
        self.assertIn(fact['id'], advertised[0]['subject_disambiguation']['candidate_ids'])
        selected = self.store.search(raw, resolve=False, subject_id=fact['id'])
        self.assertEqual([row['id'] for row in selected], [fact['id']])

    def test_candidate_match_is_prepared_before_sqlite_fts(self):
        self.remember('Quince relay checksum is amber.')
        def fts(query):
            statements = []
            with self.store.read_session(), self.store._connection() as db:
                db.set_trace_callback(statements.append)
                try:
                    self.store.search(query)
                finally:
                    db.set_trace_callback(None)
            return [sql.split('MATCH ', 1)[1].split(' AND ', 1)[0]
                    for sql in statements if 'WHERE memory_fts MATCH ' in sql]
        bare_match = fts(BARE)
        self.assertTrue(bare_match)
        self.assertEqual(fts(CARRIER), bare_match)

    def test_no_global_stopword_and_no_dropping_protected_remainder(self):
        fact = self.remember('Quince relay checksum at /srv/relay.db is amber.')
        for query in (
            'Can you tell me what Quince relay checksum is not amber?',
            'Can you tell me what Quince relay checksum at /srv/other.db is amber?',
            'Can you tell me what Quince relay checksum is "cyan"?',
            'Can you tell me what Quince relay checksum was valid on 2010-01-01?',
            'Can you tell me what checksum you signed for Quince relay?',
            'Can you tell me about Quince relay checksum',
            ' Can you tell me what Quince relay checksum?',
        ):
            with self.subTest(query=query):
                self.assertEqual(self.store.search(query), [])
        self.assertEqual([r['id'] for r in self.store.search(
            'Can you tell me what Quince relay checksum at /srv/relay.db is "amber"?')], [fact['id']])
        literal = self.remember('Can you tell me what counts as evidence.')
        # The same prefix in evidence must still supply the substantive "you".
        self.assertEqual([r['id'] for r in self.store.search('you counts evidence')], [literal['id']])

    def test_opt_in_and_literal_recall_do_not_prepare_the_request(self):
        self.remember('Quince relay checksum is amber.')
        policy = {'version': 'result-diversity-v4'}
        self.assertTrue(self.store.search(BARE, diversity_policy=policy))
        self.assertEqual(self.store.search(CARRIER, diversity_policy=policy), [])
        association = self.remember('Can you tell me what value | label | amber')
        sequence = self.remember('Can you tell me what phase | step:0 | amber')
        with patch.object(retrieval, 'normalize_query_support_input',
                          wraps=retrieval.normalize_query_support_input) as prepare:
            rows = self.store.bsc_association_recall('Can you tell me what value', 'label')['results']
            self.assertEqual([r['id'] for r in rows], [association['id']])
            rows = self.store.bsc_sequence_recall('Can you tell me what phase')['results']
            self.assertEqual([r['id'] for r in rows], [sequence['id']])
            prepare.assert_not_called()
        self.assertTrue(self.store.search(CARRIER))

    def test_legacy_cursor_refused_before_hydration_and_raw_binding_retained(self):
        self.remember('Quince relay checksum is amber.')
        self.remember('Quince relay checksum is teal.')
        args = {'query': BARE, 'limit': 1, 'as_of': AS_OF}
        encode = paging._json
        legacy_binding_keys = {'query', 'limit', 'as_of', 'prefetch', 'resolve', 'namespace',
                               'workspace', 'actor', 'order', 'freshness', 'support'}
        def encode_legacy_binding(value):
            if isinstance(value, dict) and legacy_binding_keys <= value.keys():
                value = {key: value[key] for key in legacy_binding_keys}
            return encode(value)
        with patch.object(paging, '_json', side_effect=encode_legacy_binding):
            old = self.dispatch('search_page', **args)['next_cursor']
        self.assertIsNotNone(old)
        with patch.object(paging, '_hydrate', wraps=paging._hydrate) as hydrate:
            with self.assertRaises(paging.CursorError):
                self.dispatch('search_page', cursor=old, **args)
            hydrate.assert_not_called()
        args['query'] = CARRIER
        new = self.dispatch('search_page', **args)['next_cursor']
        self.assertIsNotNone(new)
        with patch.object(paging, '_hydrate', wraps=paging._hydrate) as hydrate:
            with self.assertRaises(paging.CursorError) as error:
                self.dispatch('search_page', cursor=new, **dict(args, query=BARE))
            self.assertEqual(error.exception.restart['args']['query'], BARE)
            hydrate.assert_not_called()
        self.assertEqual(self.dispatch('search_page', cursor=new, **args)['snapshot_transition'], 'continuation')

    def test_reason_trace_reads_all_versions(self):
        from palimpsest.retrieval_reason_trace import attach
        versions = ('query-support-v1', 'query-support-v2', 'query-support-v3')
        rows = [dict(query_support_version=version, query_supported_clauses=[0]) for version in versions]
        attach(rows)
        self.assertEqual(tuple(row['retrieval_reason_trace']['support']['policy_version'] for row in rows), versions)

    def test_attribution_keeps_raw_query_commitment_and_durable_replay(self):
        fact = self.remember('Quince relay checksum is amber.')
        def receipt(query):
            reply = self.dispatch('retrieval_attribution', query=query, as_of=AS_OF)
            self.assertEqual(reply['query'], query)
            self.assertEqual([row['id'] for row in reply['attributions']], [fact['id']])
            return reply['attributions'][0]['attribution']['id']
        bare, carrier = receipt(BARE), receipt(CARRIER)
        self.assertNotEqual(bare, carrier)
        self.assertEqual(receipt(CARRIER), carrier)
        with self.store._connection() as db:
            stored = {row['id']: json.loads(row['query']) for row in db.execute('SELECT id,query FROM attribution_events')}
        self.assertEqual(set(stored), {bare, carrier})
        for ident, query in ((bare, BARE), (carrier, CARRIER)):
            self.assertEqual(stored[ident]['query_hash'], query_commitment(self.store, query, self.principal))
            self.assertEqual(stored[ident]['policy_version'], 'retrieval-attribution-v2')
            self.assertEqual(stored[ident]['as_of'], AS_OF)
