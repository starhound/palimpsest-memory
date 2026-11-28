"""Closed modifier grammar, original PR134 fixture, and real four-route safety."""
import itertools
import json
import unittest
import uuid
from unittest.mock import patch

from palimpsest import result_diversity as diversity
from tests import test_result_diversity as base


V3 = 'result-diversity-v3'
VARIANTS = (
    'Cedar backup uses SQLite durable local database replica',
    'Cedar backup uses durable local SQLite database replica',
    'Cedar backup uses local durable SQLite database replica',
    'Cedar backup uses durable SQLite local database replica',
)
REVERSAL = (
    'the project says alice trusts bob',
    'the project says bob trusts alice',
    'the project says carol trusts dave',
)
NEGATION = (
    'the project says alice does not trust bob and carol trusts dave',
    'the project says alice trusts bob and carol does not trust dave',
    'the project says alice does not trust bob and carol trusts erin',
)
NUMERIC = (
    'the project says alice sends 10 units to bob and carol sends 20 units to dave',
    'the project says alice sends 20 units to bob and carol sends 10 units to dave',
    'the project says alice sends 10 units to bob and carol sends 30 units to dave',
)


def signature(text, version=V3):
    return diversity._signature({'content': text}, version)


class ModifierGrammarTests(unittest.TestCase):
    def test_all_closed_grammar_permutations_and_aliases(self):
        for engine in ('SQLite', 'sqlite3', 'PostgreSQL'):
            for database in ('database', 'db'):
                expected = signature(f'Cedar backup uses {engine} durable local database replica')
                for modifiers in itertools.permutations((engine, 'durable', 'local')):
                    text = 'Cedar backup uses ' + ' '.join(modifiers) + f' {database} replica'
                    with self.subTest(text=text):
                        self.assertEqual(signature(text), expected)
                        self.assertEqual(signature(text.upper() + '.'), expected)
        self.assertNotEqual(signature(VARIANTS[0]), signature(VARIANTS[0].replace('SQLite', 'PostgreSQL')))

    def test_v1_v2_and_default_remain_ordered(self):
        for version in ('result-diversity-v1', 'result-diversity-v2'):
            self.assertEqual(len({signature(text, version) for text in VARIANTS}), 4)
        self.assertEqual(diversity.VERSION, 'result-diversity-v2')
        self.assertEqual(diversity.validate_policy({}, 4)['version'], 'result-diversity-v2')
        for version, count in (('result-diversity-v1', 2), ('result-diversity-v2', 1), (V3, 1)):
            self.assertEqual(len({signature(text, version) for text in
                ('project uses sqlite3 db', 'project uses sqlite database')}), count)

    def test_outside_grammar_is_exactly_v2_not_sorted_tail(self):
        # Guard attachment, repeated/dropped modifiers, qualifiers, values,
        # punctuation boundaries, unknown engines/heads and additional clauses.
        tails = (
            'SQLite durable not local database replica',
            'SQLite not durable local database replica',
            'SQLite durable local not database replica',
            'SQLite durable local database replica only',
            'only SQLite durable local database replica',
            'SQLite durable local database replica and Alice trusts Bob',
            'SQLite durable local database replica and Bob trusts Alice',
            'SQLite durable 10 local database replica',
            'SQLite durable local 10 database replica',
            'SQLite durable durable database replica',
            'SQLite local local database replica',
            'SQLite durable database replica',
            'SQLite durable local reliable database replica',
            'SQLite durable; local database replica',
            'SQLite, durable local database replica',
            'SQLite durable local database replica?',
            'SQLite durable local database replica..',
            'SQLite durable local database replica. unrelated',
            'SQLite durable local database service',
            'MySQL durable local database replica',
        )
        for text in (*('Cedar backup uses ' + tail for tail in tails),
                     *REVERSAL, *NEGATION, *NUMERIC,
                     'Cedar backup uses SQLite durable local database replica\nBob trusts Alice'):
            with self.subTest(text=text):
                self.assertEqual(signature(text), signature(text, 'result-diversity-v2'))
        for suffix in (' and Bob trusts Alice', ' with 10 units', ' not', ' only'):
            self.assertNotEqual(signature(VARIANTS[0] + suffix), signature(VARIANTS[1] + suffix))
        self.assertNotEqual(signature('Alice trusts Bob and ' + VARIANTS[0]),
                            signature('Bob trusts Alice and ' + VARIANTS[1]))

    def test_boundaries_do_not_compare_truncated_signatures(self):
        for text in (' '.join(['word'] * 129), ' '.join(['mcp'] * 43), 'é' * 2100):
            self.assertEqual(signature(text), ())
        # Prefix beyond the grammar bound falls back to complete ordered v2.
        for text in (' '.join(['word'] * 33) + ' uses durable local SQLite database replica',
                     'Cedar-backup uses durable local SQLite database replica'):
            self.assertEqual(signature(text), signature(text, 'result-diversity-v2'))

    def test_selector_preserves_prefixed_relations_and_limit_two(self):
        for texts in (REVERSAL, NEGATION, NUMERIC):
            rows = [dict(id=str(i), content=text, source='source:a', score=1.0,
                         query_support_evidence_ids=[str(i)]) for i, text in enumerate(texts, 1)]
            for version in ('result-diversity-v1', 'result-diversity-v2', V3):
                policy = diversity.validate_policy({'version': version}, 3)
                with self.subTest(texts=texts, version=version):
                    full = diversity.select(rows, 3, policy)
                    self.assertEqual([r['id'] for r in full], ['1', '2', '3'])
                    self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in full], [0, 0, 0])
                    self.assertEqual([r['id'] for r in diversity.select(rows, 2, policy)], ['1', '2'])


class ModifierPublicRoutesTests(unittest.TestCase):
    setUp = base.ResultDiversityTests.setUp
    fact = base.ResultDiversityTests.fact

    def routes(self, query='Cedar backup', policy=None, limit=4):
        args = dict(query=query, limit=limit, diversity_policy={} if policy is None else policy)
        yield 'Store.search', self.store.search(**args, principal=self.principal)
        yield 'Store.search_hybrid', self.store.search_hybrid(**args, principal=self.principal)
        for op in ('search', 'search_hybrid'):
            yield 'Service.' + op, self.service.dispatch(op, args, principal=self.principal)['results']

    def fixture(self):
        # Exact seven rows, exact order/source labels, stable UUIDs from PR134.
        fixtures = [(text, 'source:a', 'replica-a') for text in VARIANTS]
        fixtures += [(VARIANTS[0], 'source:b', 'separate-label'),
                     ('Cedar backup uses PostgreSQL durable local database replica', 'source:a', 'alternative'),
                     ('Cedar backup recovery requires offline checksum validation', 'source:a', 'recovery')]
        labels = {}
        for index, (text, source, group) in enumerate(fixtures, 1):
            with patch('palimpsest.store.uuid.uuid4', return_value=uuid.UUID(int=index)):
                labels[self.fact(text, source)['id']] = group
        return labels

    def observe(self):
        labels = self.fixture()
        report = {'version': 'diversity-modifier-evaluation-v3', 'interfaces': {}}
        with self.store._connection() as db:
            before = list(db.iterdump())
        for version in ('result-diversity-v1', 'result-diversity-v2', V3):
            policy = {'version': version}
            full = dict(self.routes(policy=policy, limit=7))
            negatives = dict(self.routes('Cedar backup encryption key', policy=policy))
            for route, rows in self.routes(policy=policy):
                self.assertEqual({labels[r['id']] for r in full[route]}, set(labels.values()))
                self.assertTrue(all(r['diversity']['relative_relevance'] >= 0.5 for r in full[route]))
                self.assertEqual(negatives[route], [])
                self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] and
                                    r['diversity_evidence_citations'] for r in rows))
                self.assertTrue(all(r['diversity']['version'] == version for r in rows))
                groups = [labels[r['id']] for r in rows]
                metric = dict(groups=groups, recall=len(set(groups)) / 4,
                              redundant_slots=len(groups) - len(set(groups)),
                              source_labels=len({r['source'] for r in rows}), unsupported_results=len(negatives[route]))
                report['interfaces'].setdefault(route, {})[version] = metric
                with self.subTest(route=route, version=version):
                    self.assertEqual(metric['source_labels'], 2)
                    self.assertEqual(metric['unsupported_results'], 0)
                    if version == V3:
                        self.assertEqual(set(groups), {'replica-a', 'separate-label', 'alternative', 'recovery'})
                        self.assertEqual(metric['recall'], 1.0)
                        self.assertEqual(metric['redundant_slots'], 0)
                    else:
                        self.assertEqual(groups, ['recovery', 'separate-label', 'replica-a', 'replica-a'])
                        self.assertEqual(metric['recall'], 0.75)
                        self.assertEqual(metric['redundant_slots'], 1)
            self.assertEqual(dict(self.routes(policy=policy)), dict(self.routes(policy=policy)))
        self.assertEqual(dict(self.routes()), dict(self.routes(policy={'version': 'result-diversity-v2'})))
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)
        for observations in report['interfaces'].values():
            old, new = observations['result-diversity-v2'], observations[V3]
            observations['delta_v3_minus_v2'] = dict(recall=new['recall'] - old['recall'],
                redundant_slots=new['redundant_slots'] - old['redundant_slots'],
                source_labels=new['source_labels'] - old['source_labels'],
                unsupported_results=new['unsupported_results'] - old['unsupported_results'])
        return report

    def test_original_seven_row_acceptance_with_separate_metrics(self):
        self.observe()

    def test_next_gap_unrecognized_modifier_uses_ordered_fallback(self):
        original = self.fact

        def with_extra_modifier(text, source='source:a', **kwargs):
            return original(text.replace('database replica', 'reliable database replica'), source, **kwargs)

        with patch.object(self, 'fact', with_extra_modifier):
            labels = self.fixture()
        for route, rows in self.routes(policy={'version': V3}):
            with self.subTest(route=route):
                groups = [labels[r['id']] for r in rows]
                self.assertEqual(groups, ['recovery', 'separate-label', 'replica-a', 'replica-a'])
                self.assertEqual(len(set(groups)) / 4, 0.75)

    def assert_relations(self, texts):
        ids = []
        for index, text in enumerate(texts, 1):
            with patch('palimpsest.store.uuid.uuid4', return_value=uuid.UUID(int=index)):
                ids.append(self.fact(text)['id'])
        for version in (None, 'result-diversity-v1', 'result-diversity-v2', V3):
            policy = {} if version is None else {'version': version}
            for route, rows in self.routes('project', policy=policy, limit=3):
                with self.subTest(route=route, version=version, limit=3):
                    self.assertEqual([r['id'] for r in rows], ids)
                    self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in rows], [0, 0, 0])
                    self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] for r in rows))
                    self.assertTrue(all(r['diversity']['relative_relevance'] >= 0.5 for r in rows))
            for route, rows in self.routes('project', policy=policy, limit=2):
                with self.subTest(route=route, version=version, limit=2):
                    self.assertEqual([r['id'] for r in rows], ids[:2])

    def test_subject_object_reversal(self):
        self.assert_relations(REVERSAL)

    def test_negation_attachment(self):
        self.assert_relations(NEGATION)

    def test_numeric_relation_attachment(self):
        self.assert_relations(NUMERIC)

    def test_object_negation_attachment(self):
        self.assert_relations((
            'the project uses SQLite not durable local database replica',
            'the project uses SQLite durable not local database replica',
            'the project uses SQLite durable local not database replica',
        ))

    def test_object_numeric_attachment(self):
        self.assert_relations((
            'the project uses SQLite durable 10 local 20 database replica',
            'the project uses SQLite durable 20 local 10 database replica',
            'the project uses SQLite durable 10 local 30 database replica',
        ))


class V3SecurityCompatibilityTests(base.ResultDiversityTests):
    """Run every established diversity admission/security test under v3.

    Compatibility/default-version assertions remain unchanged and run separately
    in ResultDiversityTests; here only route-based admission uses explicit v3.
    """
    def routes(self, query='Cedar backup', **kwargs):
        args = dict(query=query, diversity_policy={'version': V3}, principal=self.principal, **kwargs)
        yield self.store.search(**args)
        yield self.store.search_hybrid(**args)
        args.pop('principal')
        for op in ('search', 'search_hybrid'):
            yield self.service.dispatch(op, args, principal=self.principal)['results']

    def test_duplicates_do_not_crowd_independent_evidence_and_distinct_fact(self):
        # Original includes a v2 metadata assertion; preserve it in the base
        # suite, and test the same selection/citation assertions with v3 here.
        for i in range(8):
            self.fact('Cedar backup uses SQLite reliable durable local storage replica' + '.' * (i + 1))
        independent = self.fact('Cedar backup uses SQLite reliable durable local storage replica', 'source:b')
        distinct = self.fact('Cedar backup recovery requires offline checksum validation')
        for rows in self.routes(limit=3):
            self.assertIn(independent['id'], {r['id'] for r in rows})
            self.assertIn(distinct['id'], {r['id'] for r in rows})
            self.assertTrue(all(r['diversity']['version'] == V3 for r in rows))
            self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] for r in rows))


    def test_v3_unchanged_negative_corpus(self):
        from palimpsest.negative_query_evaluation import run_negative_query_evaluation
        from palimpsest.store import Store
        search, hybrid = Store.search, Store.search_hybrid

        def lexical(store, *args, **kwargs):
            kwargs.setdefault('diversity_policy', {'version': V3})
            return search(store, *args, **kwargs)

        def hybrid_route(store, *args, **kwargs):
            kwargs.setdefault('diversity_policy', {'version': V3})
            return hybrid(store, *args, **kwargs)

        with patch.object(Store, 'search', lexical), patch.object(Store, 'search_hybrid', hybrid_route):
            report = run_negative_query_evaluation()
        self.assertTrue(report['passed'])
        self.assertEqual(report['dataset_sha256'],
                         '4d1ce5a373c6963dffeefae5b7c9473a90c2ca65c7ce57023048f8decb7ff20f')
        for route, observation in report['interfaces'].items():
            with self.subTest(route=route):
                self.assertEqual(observation['negative_metrics']['false_positives'], 0)
                self.assertEqual(observation['negative_metrics']['queries'], 36)
                self.assertEqual(observation['negative_metrics']['errors'], 0)
                self.assertEqual(observation['control_metrics']['recalled'], 8)
                self.assertEqual(observation['control_metrics']['errors'], 0)


class V3WitnessGateTests(base.DiversityWitnessGateTests):
    def routes(self):
        for search in base.test_query_support.QuerySupportTests.routes(self):
            yield lambda query, search=search, **kw: search(query, diversity_policy={'version': V3}, **kw)


if __name__ == '__main__':
    unittest.main()
