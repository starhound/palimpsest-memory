"""Opt-in bounded relationship retrieval; synthetic SQLite only."""
import unittest
from palimpsest.identity import Identity
from tests import test_temporal_expiry_parity as expiry
from tests.test_temporal_intervals import repair_fixture


class MultihopTests(unittest.TestCase):
    setUp = expiry.TemporalExpiryParityTests.setUp
    _fact = expiry.TemporalExpiryParityTests._fact
    query = 'Atlas owner manager role'

    def remember(self, text, **kwargs):
        row = self.store.remember(text, 'test', t_valid='2026-01-02T00:00:00Z', **kwargs)
        repair_fixture(self, self.store, row)
        return row

    def fixture(self):
        texts = ['Atlas owner is Mira', 'Mira member of Platform', 'Platform manager role is Dana']
        entities = [['Atlas', 'Mira'], ['Mira', 'Platform'], ['Platform', 'Dana']]
        ids = []
        for text, names in zip(texts, entities):
            ids.append(self.remember(text, entities=names)['id'])
        return ids

    def search(self, **policy):
        return self.store.search(self.query, limit=10, resolve=False, as_of='2026-11-01T00:00:00Z',
                                 relationship_policy={'max_hops': 2, **policy})

    def test_opt_in_recall_exact_chain_and_default_abstention(self):
        ids = self.fixture()
        self.assertEqual(self.store.search(self.query, resolve=False), [])
        self.assertEqual(self.search(max_hops=1), [])
        rows = self.search()
        self.assertEqual([r['id'] for r in rows], ids)
        chain = rows[0]['relationship_chain']
        self.assertEqual(chain['revision_ids'], ids)
        self.assertEqual([e['entity'] for e in chain['edges']], ['Mira', 'Platform'])
        self.assertEqual([c['revision_id'] for c in chain['citations']], ids)
        self.assertEqual(chain['evidence_policy'], 'lexical_chain_not_entailment')
        self.assertEqual(chain['unsupported_joins'], ['predicate_entailment', 'temporal_interval_join'])

    def test_no_signal_and_shared_entity_are_not_predicate_proof(self):
        self.fixture()
        for query in ('Atlas owner encryption secret', 'unknown quux manager role', 'the and who'):
            self.assertEqual(self.store.search(query, relationship_policy={'max_hops': 3}), [])

    def test_each_intermediate_gate_breaks_chain(self):
        ids = self.fixture()
        self.assertEqual([row['id'] for row in self.search()], ids)
        gates = {'visibility': 'private', 'workspace': 'elsewhere', 'namespace': 'other',
                 'stale_status': 'unverifiable', 'provenance_complete': 0,
                 'support_score': 0.0, 'conflict_status': 'unresolved',
                 'status': 'tombstoned', 'category': 'secret', 't_invalid': '2026-01-03T00:00:00Z'}
        with self.store._connection() as db:
            original = dict(db.execute('SELECT * FROM memories WHERE id=?', (ids[1],)).fetchone())
        for key, value in gates.items():
            with self.subTest(gate=key):
                with self.store._connection(write=True) as db:
                    db.execute(f'UPDATE memories SET {key}=? WHERE id=?', (value, ids[1]))
                self.assertEqual(self.search(), [])
                with self.store._connection(write=True) as db:
                    db.execute(f'UPDATE memories SET {key}=? WHERE id=?', (original[key], ids[1]))
                self.assertEqual([row['id'] for row in self.search()], ids)

    def test_principal_and_point_in_time_apply_to_every_edge(self):
        ids = self.fixture()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='a',owner_deployment='d',t_valid='2026-06-01T00:00:00Z' WHERE id=?", (ids[1],))
        args = dict(relationship_policy={'max_hops': 2}, resolve=False)
        self.assertEqual(self.store.search(self.query, as_of='2026-05-01T00:00:00Z', principal=Identity('a','d','w'), **args), [])
        self.assertEqual(self.store.search(self.query, as_of='2026-07-01T00:00:00Z', principal=Identity('x','d','w'), **args), [])
        self.assertEqual(len(self.store.search(self.query, as_of='2026-07-01T00:00:00Z', principal=Identity('a','d','w'), **args)), 3)

    def test_metadata_only_bridge_and_disconnected_predicates_rejected(self):
        ids = self.fixture()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET content='Unrelated member of Platform' WHERE id=?", (ids[1],))
        self.assertEqual(self.search(), [])

    def test_cycles_bounds_truncation_and_deterministic_fallback(self):
        ids = self.fixture()
        self.remember('Platform member of Mira', entities=['Platform','Mira'])
        a, b = self.search(max_hops=3), self.search(max_hops=3)
        self.assertEqual(a, b)
        for row in a:
            chain = row['relationship_chain']['revision_ids']
            self.assertEqual(len(chain), len(set(chain)))
            self.assertLessEqual(len(chain), 4)
        rows = self.search(max_results=1)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows.metadata['truncated'])
        self.assertIn('result_limit', rows.metadata['truncation_reasons'])
        self.assertFalse(rows[0]['relationship_chain']['evidence_complete_in_response'])
        self.assertEqual(len(rows[0]['relationship_chain']['omitted_revision_ids']), 2)
        chain = rows[0]['relationship_chain']['revision_ids']
        self.assertEqual((chain[0], chain[-1], len(chain)), (ids[0], ids[-1], 3))
        for policy in ({'max_expansions': 1}, {'max_work': 1}, {'max_sql_steps': 1}):
            rows = self.search(**policy)
            self.assertEqual(rows, [])
            self.assertTrue(rows.metadata['truncated'])
        self.assertEqual(self.search(max_hops=0), [])

    def test_policy_validation_and_interval_refusal(self):
        for policy in (False, [], {'oops': 1}, {'max_hops': True}, {'max_hops': 4},
                       {'max_results': 65}, {'max_expansions': 129}, {'max_work': 4097},
                       {'max_sql_steps': 200001}, {'version': []}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                self.store.search('Atlas owner', relationship_policy=policy)
        for op in ('search', 'search_hybrid'):
            with self.assertRaises(ValueError):
                self.service.dispatch(op, {'query': self.query, 'relationship_policy': {}, 'overlap_start': '2026-01-01T00:00:00Z'})
        for op in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
            with self.assertRaises(ValueError):
                self.service.dispatch(op, {'query': self.query, 'relationship_policy': {}})

    def test_interval_policy_requires_explicit_version_and_bound(self):
        with self.assertRaisesRegex(ValueError, 'interval bounds require'):
            self.store.search(self.query, relationship_policy={},
                              overlap_start='2026-01-01T00:00:00Z')
        with self.assertRaisesRegex(ValueError, 'requires an overlap bound'):
            self.store.search(self.query,
                              relationship_policy={'version': 'relationship-interval-v1'})
        with self.assertRaisesRegex(ValueError, 'as_of and overlap'):
            self.store.search(self.query,
                              relationship_policy={'version': 'relationship-interval-v1'},
                              overlap_start='2026-01-01T00:00:00Z',
                              as_of='2026-01-02T00:00:00Z')

    def test_interval_policy_requires_nonempty_overlap_on_each_edge(self):
        ids = self.fixture()
        with self.store._connection(write=True) as db:
            # Adjacent half-open intervals do not overlap, even though each
            # independently intersects the caller's broad query window.
            db.execute("UPDATE memories SET t_valid='2026-01-02T00:00:00Z', t_invalid='2026-01-05T00:00:00Z' WHERE id=?", (ids[0],))
            db.execute("UPDATE memories SET t_valid='2026-01-05T00:00:00Z', t_invalid='2026-01-09T00:00:00Z' WHERE id=?", (ids[1],))
            db.execute("UPDATE memories SET t_valid='2026-01-03T00:00:00Z', t_invalid=NULL WHERE id=?", (ids[2],))
        args = {'relationship_policy': {'version': 'relationship-interval-v1'},
                'overlap_start': '2026-01-01T00:00:00Z',
                'overlap_end': '2026-01-10T00:00:00Z', 'resolve': False,
                'limit': 10}
        self.assertEqual(self.store.search(self.query, **args), [])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_valid='2026-01-04T00:00:00Z' WHERE id=?", (ids[1],))
        rows = self.store.search(self.query, **args)
        self.assertEqual([row['id'] for row in rows], ids)
        chain = rows[0]['relationship_chain']
        self.assertEqual(chain['policy_version'], 'relationship-interval-v1')
        self.assertEqual(chain['requested_overlap'], {
            'start': '2026-01-01T00:00:00Z', 'end': '2026-01-10T00:00:00Z',
            'bounds': '[start,end)'})
        self.assertEqual([edge['valid_overlap'] for edge in chain['edges']], [
            {'start': '2026-01-04T00:00:00Z', 'end': '2026-01-05T00:00:00Z', 'bounds': '[start,end)'},
            {'start': '2026-01-04T00:00:00Z', 'end': '2026-01-09T00:00:00Z', 'bounds': '[start,end)'},
        ])
        self.assertEqual(rows.metadata['version'], 'relationship-interval-v1')
        self.assertNotIn('temporal_interval_join', rows.metadata['unsupported_joins'])
        self.assertEqual([row['id'] for row in self.store.search_hybrid(self.query, **args)], ids)
        service_result = self.service.dispatch('search_hybrid', dict(args, query=self.query))
        self.assertEqual([row['id'] for row in service_result['results']], ids)
        self.assertEqual(service_result['relationship_retrieval']['version'], 'relationship-interval-v1')
        open_left = self.store.search(self.query, **dict(args, overlap_start=None))
        self.assertEqual([row['id'] for row in open_left], ids)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private', owner_agent='a', owner_deployment='d' WHERE id=?", (ids[1],))
        from palimpsest.identity import Identity
        self.assertEqual(self.store.search(self.query, principal=Identity('x', 'd', 'w'), **args), [])
        self.assertEqual([row['id'] for row in self.store.search(
            self.query, principal=Identity('a', 'd', 'w'), **args)], ids)

    def test_interval_policy_uses_offset_normalization_and_byte_cap(self):
        ids = self.fixture()
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_valid='2026-03-08T06:30:00Z', t_invalid='2026-03-08T08:30:00Z' WHERE id=?", (ids[0],))
            db.execute("UPDATE memories SET t_valid='2026-03-08T07:00:00Z', t_invalid='2026-03-08T09:00:00Z' WHERE id=?", (ids[1],))
        rows = self.store.search(self.query, limit=10, resolve=False,
            relationship_policy={'version': 'relationship-interval-v1'},
            overlap_start='2026-03-08T01:00:00-06:00',
            overlap_end='2026-03-08T04:00:00-05:00')
        self.assertEqual([row['id'] for row in rows], ids)
        self.assertEqual(rows[0]['relationship_chain']['requested_overlap']['start'],
                         '2026-03-08T07:00:00Z')
        self.assertEqual(rows[0]['relationship_chain']['requested_overlap']['end'],
                         '2026-03-08T09:00:00Z')

        # The evidence budget is serialized UTF-8 bytes, including chain
        # metadata, and an overlarge individual witness fails closed.
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET content=? WHERE id=?",
                       ('Mira member of Platform manager role ' + ('x' * 270000), ids[1]))
        limited = self.store.search(self.query, limit=10, resolve=False,
            relationship_policy={'version': 'relationship-interval-v1'},
            overlap_start='2026-03-08T07:00:00Z', overlap_end='2026-03-08T09:00:00Z')
        self.assertIn('serialized_evidence_limit', limited.metadata['truncation_reasons'])
        self.assertLessEqual(limited.metadata['serialized_evidence_bytes'],
                             limited.metadata['max_serialized_evidence_bytes'])
        self.assertTrue(limited.metadata['truncated'])
        self.assertTrue(all(len(row['content']) < 270000 for row in limited))
        self.assertTrue(all(not row['relationship_chain']['evidence_complete_in_response']
                            for row in limited))

    def test_prefetch_retention_future_and_stale_endpoint_break_chain(self):
        ids = self.fixture()
        self.assertEqual([row['id'] for row in self.search()], ids)
        for index in range(3):
            for key, value in (('t_valid', '2099-01-01T00:00:00Z'), ('stale_status', 'unverifiable'),
                               ('provenance_complete', 0), ('conflict_status', 'unresolved')):
                with self.subTest(index=index, gate=key):
                    with self.store._connection(write=True) as db:
                        old = db.execute(f'SELECT {key} FROM memories WHERE id=?', (ids[index],)).fetchone()[0]
                        db.execute(f'UPDATE memories SET {key}=? WHERE id=?', (value, ids[index]))
                    self.assertEqual(self.search(), [])
                    with self.store._connection(write=True) as db:
                        db.execute(f'UPDATE memories SET {key}=? WHERE id=?', (old, ids[index]))
                    self.assertEqual([row['id'] for row in self.search()], ids)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET category='operational' WHERE id=?", (ids[1],))
        self.assertTrue(self.search())
        self.assertEqual(self.store.search(self.query, prefetch=True, relationship_policy={}), [])
        self.service.dispatch('set_retention', {'fact_id': ids[1], 'expires_at': '2026-01-03T00:00:00Z', 'policy': 'suppress'})
        self.assertEqual(self.search(), [])

    def test_sibling_predicate_pooling_is_not_a_chain(self):
        self.remember('Atlas owner is Mira', entities=['Atlas', 'Mira'])
        self.remember('Mira manager is Dana', entities=['Mira', 'Dana'])
        self.remember('Mira role is Operator', entities=['Mira', 'Operator'])
        # Revisiting Mira through a different sibling is an unsupported fan-out
        # join, not a progressively connected relationship chain.
        self.assertEqual(self.search(), [])

    def test_three_hop_positive_control_and_non_mutating_read(self):
        from palimpsest.store import Store
        ids = self.fixture()
        ids.append(self.remember('Dana title is Director', entities=['Dana', 'Director'])['id'])
        args = {'query': 'Atlas owner manager role title', 'limit': 10, 'resolve': False,
                'as_of': '2026-11-01T00:00:00Z'}
        with self.store._connection() as db:
            before = db.execute('SELECT count(*) FROM audit_events').fetchone()[0]
        self.assertEqual(self.store.search(**args, relationship_policy={'max_hops': 2}), [])
        rows = self.store.search(**args, relationship_policy={'max_hops': 3})
        self.assertEqual([row['id'] for row in rows], ids)
        self.assertEqual(rows[0]['relationship_chain']['scope'], {'namespace': 'n', 'workspace': 'w'})
        for key, val in (('work', 4096), ('expansions', 128), ('sql_steps', 200000)):
            self.assertLessEqual(rows.metadata[key], val)
        reader = Store(self.db_path, namespace='n', workspace='w', read_only=True)
        self.assertEqual(reader.search(**args, relationship_policy={'max_hops': 3}), rows)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM audit_events').fetchone()[0], before)

    def test_store_service_hybrid_deterministic_and_empty_metadata(self):
        ids = self.fixture()
        args = {'query': self.query, 'relationship_policy': {'max_hops': 2}, 'resolve': False,
                'as_of': '2026-11-01T00:00:00Z'}
        expected = self.store.search(**args)
        self.assertEqual([row['id'] for row in expected], ids)
        self.assertEqual(self.store.search_hybrid(**args), expected)
        for op in ('search', 'search_hybrid'):
            result = self.service.dispatch(op, args)
            self.assertEqual([row['id'] for row in result['results']], ids)
            without_reason_trace = [{key: value for key, value in row.items()
                                     if key != 'retrieval_reason_trace'}
                                    for row in result['results']]
            self.assertEqual(without_reason_trace, expected)
            self.assertEqual(result['retrieval_reason_trace']['traced_result_count'], len(ids))
            self.assertEqual(result['relationship_retrieval'], expected.metadata)
            empty = self.service.dispatch(op, dict(args, relationship_policy={'max_work': 1}))
            self.assertEqual(empty['retrieval_status'], 'insufficient_evidence')
            self.assertTrue(empty['relationship_retrieval']['truncated'])

    def test_unchanged_negative_corpus_and_recall_controls_with_opt_in(self):
        from unittest.mock import patch
        from palimpsest.store import Store
        from palimpsest.service import Service
        from palimpsest.negative_query_evaluation import run_negative_query_evaluation
        search, hybrid = Store.search, Store.search_hybrid
        dispatch = Service.dispatch
        repaired = []

        def verified_dispatch(service, operation, args, **kwargs):
            result = dispatch(service, operation, args, **kwargs)
            if operation == 'remember':
                # Only the evaluator's fresh synthetic corpus is in scope.
                self.assertEqual(service.store.namespace, 'evaluation/negative-query-v1')
                self.assertTrue(args['source'].startswith('evaluation:negative-query-v1:'))
                row = service.store.inspect(result['id'], principal=kwargs['principal'])
                repaired.append(repair_fixture(self, service.store, row, kwargs['principal']))
            return result

        def bounded_search(store, *args, **kwargs):
            kwargs.setdefault('relationship_policy', {'max_hops': 3})
            return search(store, *args, **kwargs)

        def bounded_hybrid(store, *args, **kwargs):
            kwargs.setdefault('relationship_policy', {'max_hops': 3})
            return hybrid(store, *args, **kwargs)

        with patch.object(Store, 'search', bounded_search), patch.object(Store, 'search_hybrid', bounded_hybrid), \
                patch.object(Service, 'dispatch', verified_dispatch):
            report = run_negative_query_evaluation()
        self.assertEqual(len(repaired), 32)
        self.assertTrue(report['passed'], report)
        for interface in report['interfaces'].values():
            self.assertEqual(interface['negative_metrics']['false_positives'], 0)
            self.assertEqual(interface['negative_metrics']['queries'], 36)
            self.assertEqual(interface['negative_metrics']['errors'], 0)
            self.assertEqual(interface['control_metrics']['recalled'], 8)
            self.assertEqual(interface['control_metrics']['errors'], 0)


if __name__ == '__main__':
    unittest.main()
