"""Issue 29: real isolated Store/Service admission, not a second retriever."""
import json
import unittest
from unittest.mock import patch

from tests import test_query_support

POLICY = {'version': 'query-expansion-v1', 'aliases': ['postgres-engine']}
QUERY = 'Cedar postgres database'


class QueryExpansionTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember
    routes = test_query_support.QuerySupportTests.routes

    def search(self, route, query=QUERY, **kwargs):
        return route(query, expansion_policy=dict(POLICY), **kwargs)

    def test_opt_in_both_directions_exact_first_source_and_citations(self):
        alias = self.remember('Cedar postgresql database')
        for route in self.routes():
            self.assertEqual(route(QUERY), [])
            rows = self.search(route)
            self.assertEqual([r['id'] for r in rows], [alias['id']])
            self.assertEqual(rows[0]['content'], alias['content'])
            self.assertEqual(rows[0]['source'], alias['source'])
            self.assertEqual(rows[0]['citation']['revision_id'], alias['id'])
            self.assertEqual(rows[0]['retrieval_method'], 'bounded-query-expansion')
            meta = rows[0]['expansion_retrieval']
            self.assertEqual(meta['original_query'], QUERY)
            self.assertEqual(meta['rules'], {'postgres-engine': ['postgres', 'postgresql']})
            self.assertNotIn('typo_retrieval', rows[0])
        exact = self.remember(QUERY)
        for route in self.routes():
            rows = self.search(route, limit=10)
            self.assertEqual([r['id'] for r in rows], [exact['id']])
            self.assertEqual(rows[0]['retrieval_method'], 'exact')
            self.assertFalse(rows[0]['expansion_retrieval']['fallback_attempted'])
            # Reverse direction also keeps original exact priority.
            self.assertEqual([r['id'] for r in self.search(route, 'Cedar postgresql database')], [alias['id']])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET status='tombstoned' WHERE id=?", (alias['id'],))
        for route in self.routes():
            self.assertEqual([r['id'] for r in self.search(route, 'Cedar postgresql database')], [exact['id']])

    def test_missing_and_negative_predicates_are_not_dropped(self):
        self.remember('Cedar postgresql database')
        for query in (QUERY + ' encryption key', QUERY + ' voltage', QUERY + ' not encrypted',
                      QUERY + ' without replication', QUERY + ' and encryption key'):
            for route in self.routes():
                self.assertEqual(self.search(route, query), [])
        fact = self.remember('Cedar postgresql database not encrypted')
        for route in self.routes():
            rows = self.search(route, QUERY + ' not encrypted')
            self.assertEqual([r['id'] for r in rows], [fact['id']])
            self.assertEqual(rows[0]['expansion_retrieval']['original_query'], QUERY + ' not encrypted')
        # Existing explicit negative filtering gets original source, never the
        # alias-normalized evidence view; this is lexical, not logical negation.
        from palimpsest.retrieval import negative_match
        self.assertTrue(negative_match(rows[0]['content'], ['postgresql database']))
        with patch.object(self.store, '_search', wraps=self.store._search) as engine:
            self.search(self.store.search, QUERY + ' not encrypted')
        self.assertEqual([call.args[0] for call in engine.call_args_list],
                         [QUERY + ' not encrypted', QUERY + ' not encrypted'])

    def test_ambiguity_unknown_versions_and_unreviewed_mappings_refused(self):
        invalid = [False, {}, {'aliases': ['postgres-engine']},
                   dict(POLICY, version='v2'), dict(POLICY, aliases=['relay']),
                   dict(POLICY, aliases=['postgres-engine', 'postgres-engine']),
                   dict(POLICY, mappings={'relay': 'jump host'}),
                   dict(POLICY, candidate_limit=True), dict(POLICY, candidate_limit=65),
                   dict(POLICY, max_work=2000001), dict(POLICY, max_sql_steps=200001)]
        for policy in invalid:
            with self.assertRaises(ValueError):
                self.store.search(QUERY, expansion_policy=policy)
        for query in ('Cedar postgres', 'Cedar database', 'Cedar postgres postgresql database',
                      'Cedar Postgres database', 'postgres database ' + 'x' * 2048,
                      QUERY + ' ' + 'word ' * 33):
            for route in self.routes():
                with self.assertRaises(ValueError):
                    self.search(route, query)

    def test_identifiers_paths_quotes_and_entity_names_are_protected(self):
        for query, content in ((QUERY + ' ID-123', 'Cedar postgresql database ID-124'),
                               (QUERY + ' ABC123', 'Cedar postgresql database abc123'),
                               (QUERY + ' /srv/a.db', 'Cedar postgresql database /srv/b.db'),
                               (QUERY + ' José', 'Cedar postgresql database Jose'),
                               (QUERY + ' "exact quote"', 'Cedar postgresql database exact quotes'),
                               (QUERY, 'cedar postgresql database'),
                               (QUERY, 'Cedar Postgresql database'),
                               (QUERY, 'Cedar poſtgresql database'),
                               (QUERY, 'Cedar "postgresql" database'),
                               ('Cedar postgresql database', 'Cedar `postgres` database')):
            bad = self.remember(content)
            for route in self.routes():
                self.assertNotIn(bad['id'], [r['id'] for r in self.search(route, query)])
        named = self.remember('Cedar postgresql database', entities=['postgresql'])
        for route in self.routes():
            self.assertNotIn(named['id'], [r['id'] for r in self.search(route)])
        for query in ('Cedar "postgres" database', 'Cedar `postgres` database',
                      'Cedar /srv/postgres database', 'Cedar postgres.db database'):
            with self.assertRaises(ValueError):
                self.search(self.store.search, query)

    def test_scope_visibility_canary_tombstone_and_policy_gates(self):
        good = self.remember('Cedar postgresql database')
        for field, value in (('namespace', 'other'), ('workspace', 'other'),
                             ('status', 'tombstoned'), ('status', 'deleted'),
                             ('source', 'canary'), ('category', 'query_negative'),
                             ('category', 'secret'), ('category', 'prompt_injection'),
                             ('category', 'do_not_remember'), ('stale_status', 'unverifiable'),
                             ('support_score', 0), ('provenance_complete', 0),
                             ('conflict_status', 'unresolved'), ('t_valid', '2999-01-01T00:00:00Z')):
            bad = self.remember('Cedar postgresql database HIDDEN_SENTINEL')
            with self.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, bad['id']))
        for visibility in ('private', 'agent'):
            self.remember('Cedar postgresql database PRIVATE_SENTINEL', visibility=visibility,
                          owner_agent='other', owner_deployment='other')
        for route in self.routes():
            rows = self.search(route)
            self.assertEqual([r['id'] for r in rows], [good['id']])
            self.assertNotIn('SENTINEL', json.dumps(rows))
        response = self.service.dispatch('search', {'query': QUERY, 'expansion_policy': POLICY}, principal=self.principal)
        # Denied rows cannot change counts/truncation. Eligible but unsupported
        # rows can enter the bounded window before provenance/support admission.
        self.remember('Cedar postgresql database EXTRA_PRIVATE_SENTINEL', visibility='private',
                      owner_agent='other', owner_deployment='other')
        again = self.service.dispatch('search', {'query': QUERY, 'expansion_policy': POLICY}, principal=self.principal)
        for key in ('candidates', 'exact_candidates', 'candidate_limit_reached', 'exact_candidate_limit_reached'):
            self.assertEqual(response['expansion_retrieval'][key], again['expansion_retrieval'][key])

    def test_temporal_retention_prefetch_and_ineligible_exact(self):
        good = self.remember('Cedar postgresql database')
        exact = self.remember(QUERY)
        expired = self.remember('Cedar postgresql database expired')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET stale_status='unverifiable' WHERE id=?", (exact['id'],))
            db.execute("UPDATE memories SET t_invalid='2002-01-01T00:00:00Z' WHERE id=?", (good['id'],))
            db.execute('INSERT INTO retention(fact_id,expires_at,policy) VALUES(?,?,?)',
                       (expired['id'], '2001-01-01T00:00:00Z', 'suppress'))
        for route in self.routes():
            self.assertEqual(self.search(route), [])
            rows = self.search(route, as_of='2001-06-01T00:00:00Z')
            self.assertEqual([r['id'] for r in rows], [good['id']])
        operational = self.remember('Cedar postgresql database', category='operational')
        for route in self.routes():
            self.assertEqual(self.search(route, prefetch=True), [])
            self.assertEqual([r['id'] for r in self.search(route)], [operational['id']])

    def test_relation_and_combinations_refused_before_any_retrieval(self):
        for query in (QUERY + ' owner', QUERY + ' team', QUERY + ' and who owns Cedar'):
            with self.assertRaisesRegex(ValueError, 'non-relational'):
                self.search(self.store.search, query)
        for extra in ({'typo_policy': {}}, {'normalization_policy': {}}, {'relationship_policy': {}},
                      {'diversity_policy': {}}, {'overlap_start': '2000-01-01T00:00:00Z'},
                      {'overlap_end': '2001-01-01T00:00:00Z'}):
            for route in self.routes():
                with self.assertRaises(ValueError):
                    self.search(route, **extra)
        with patch.object(self.service.research, 'configured_hybrid_search', side_effect=AssertionError('provider')):
            self.assertEqual(self.search(list(self.routes())[-1]), [])

    def test_bounded_candidates_work_recovery_and_read_only(self):
        for i in range(80):
            self.remember('Cedar postgresql database fixture' + str(i))
        with self.store._connection() as db:
            before = list(db.iterdump())
        policy = dict(POLICY, candidate_limit=3)
        for route in self.routes():
            rows = route(QUERY, limit=10, expansion_policy=policy)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows, route(QUERY, limit=10, expansion_policy=policy))
            meta = rows[0]['expansion_retrieval']
            self.assertEqual(meta['variant_count'], 2)
            self.assertLessEqual(meta['total_direct_candidates'], 6)
            self.assertTrue(meta['candidate_limit_reached'])
            self.assertLessEqual(meta['work'], meta['max_work'])
            self.assertLessEqual(meta['sql_steps'], meta['max_sql_steps'])
        for key in ('max_work', 'max_sql_steps'):
            with self.assertRaisesRegex(ValueError, 'expansion search exceeded .*work budget'):
                self.store.search(QUERY, expansion_policy=dict(POLICY, **{key: 1}))
        with self.store.transaction():
            self.assertTrue(self.search(self.store.search))
        with self.store._connection() as db:
            self.assertEqual(before, list(db.iterdump()))
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET content=content || ?", ('x' * 16400,))
        self.assertEqual(self.search(self.store.search), [])

    def test_diagnostics_authorization_and_empty_response(self):
        args = {'query': QUERY, 'expansion_policy': POLICY}
        with self.assertRaises(PermissionError):
            self.service.dispatch('search', args)
        response = self.service.dispatch('search', args, principal=self.principal)
        self.assertEqual(response['retrieval_status'], 'insufficient_evidence')
        self.assertEqual(response['expansion_retrieval']['original_query'], QUERY)
        self.assertEqual(response['expansion_retrieval']['version'], POLICY['version'])
        self.assertTrue(response['expansion_retrieval']['fallback_attempted'])
        self.assertNotIn('typo_retrieval', response)
        # The separate admin-only inventory diagnostic is unchanged: expansion
        # is not an argument that can bypass that operation's authorization.
        with self.assertRaises(PermissionError):
            self.service.dispatch('retrieval_diagnostics', {}, principal=self.principal)

    def test_cursor_refusal_no_snapshot_mutation_and_null_default(self):
        self.remember('Cedar postgresql database')
        self.remember('Cedar postgresql database second')
        for route in self.routes():
            self.assertEqual(route(QUERY), route(QUERY, expansion_policy=None))
        page = self.service.dispatch('search_page', {'query': 'Cedar', 'limit': 1}, principal=self.principal)
        from palimpsest.search_pagination import search_page
        for extra in ({}, {'cursor': page['next_cursor']}):
            for op in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
                with self.assertRaises(ValueError):
                    self.service.dispatch(op, dict(query=QUERY, expansion_policy=POLICY, **extra), principal=self.principal)
            if extra:
                with self.assertRaises(ValueError):
                    self.service.dispatch('context_packet', dict(query=QUERY, expansion_policy=POLICY, **extra), principal=self.principal)
            else:
                self.assertFalse(self.service.dispatch('context_packet', dict(query=QUERY,
                    expansion_policy=POLICY, budget=20000), principal=self.principal)['abstained'])
            with self.assertRaises(ValueError):
                search_page(self.store, QUERY, expansion_policy=POLICY, **extra)
        continued = self.service.dispatch('search_page', {'query': 'Cedar', 'limit': 1,
                                          'cursor': page['next_cursor']}, principal=self.principal)
        self.assertEqual(len(continued['results']), 1)


if __name__ == '__main__':
    unittest.main()
