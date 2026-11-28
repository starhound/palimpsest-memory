"""Issue 26: lexical inventory tie balancing, never semantic equivalence."""
import unittest
import uuid
from unittest.mock import patch

from contracts.operations import argument_schema
from palimpsest import result_diversity as diversity
from tests import test_result_diversity as base
from tests import test_result_diversity_v3 as v3


V4 = 'result-diversity-v4'
VERSIONS = ('result-diversity-v1', 'result-diversity-v2', v3.V3, V4)


def rows(texts, source='source:a'):
    return [dict(id=str(i), content=text, source=source, score=1.0,
                 query_support_evidence_ids=[str(i)]) for i, text in enumerate(texts, 1)]


class InventorySelectorTests(unittest.TestCase):
    def choose(self, candidates, limit=None, version=V4, **policy):
        limit = len(candidates) if limit is None else limit
        return diversity.select(candidates, limit,
            diversity.validate_policy(dict(version=version, **policy), limit))

    def test_crowded_inventory_balances_only_ties_without_duplicate_judgment(self):
        texts = [text.replace('database replica', 'reliable database replica') for text in v3.VARIANTS]
        candidates = rows(texts + [texts[0].replace('SQLite', 'PostgreSQL')])
        result = self.choose(candidates)
        self.assertEqual([r['id'] for r in result], ['1', '5', '2', '3', '4'])
        self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in result], [0] * 5)
        self.assertEqual([r['diversity']['same_source_tied_inventory_results'] for r in result], [0, 0, 1, 2, 3])
        self.assertEqual(candidates, rows(texts + [texts[0].replace('SQLite', 'PostgreSQL')]))
        self.assertEqual(result, self.choose(list(reversed(candidates))))
        self.assertEqual(diversity._signature(candidates[0], V4),
                         diversity._signature(candidates[0], 'result-diversity-v2'))
        self.assertNotEqual(diversity._signature(candidates[0], V4),
                            diversity._signature(candidates[1], V4))

    def test_no_inventory_balancing_across_relevance_source_or_missing_source(self):
        texts = list(v3.VARIANTS) + [v3.VARIANTS[0].replace('SQLite', 'PostgreSQL')]
        for mode in ('score', 'source', 'missing'):
            candidates = rows(texts)
            for index, row in enumerate(candidates):
                if mode == 'score':
                    row['score'] = 1.0 - index / 100
                elif mode == 'source':
                    row['source'] += str(index)
                else:
                    row['source'] = None
            result = self.choose(candidates)
            self.assertEqual([r['id'] for r in result], ['1', '2', '3', '4', '5'], mode)
            self.assertTrue(all(r['diversity']['same_source_tied_inventory_results'] == 0 for r in result))

    def test_two_orderings_are_not_a_crowded_inventory(self):
        result = self.choose(rows([*v3.VARIANTS[:2], v3.VARIANTS[0].replace('SQLite', 'PostgreSQL')]))
        self.assertEqual([r['id'] for r in result], ['1', '2', '3'])

    def test_floor_distinct_values_and_full_window_are_retained(self):
        candidates = rows([*v3.VARIANTS,
            v3.VARIANTS[0].replace('SQLite', 'PostgreSQL'),
            v3.VARIANTS[0].replace('local', 'remote')])
        full = self.choose(candidates)
        self.assertEqual({r['id'] for r in full}, {r['id'] for r in candidates})
        self.assertEqual([r['id'] for r in full[:3]], ['1', '5', '6'])
        candidates[-1]['score'] = 0.49
        full = self.choose(candidates)
        self.assertNotIn('6', [r['id'] for r in full])
        self.assertTrue(all(r['diversity']['relative_relevance'] >= 0.5 for r in full))

    def test_numeric_and_negation_inventories_never_balance(self):
        for marker in ('not', 'never', 'without', '10', 'v2'):
            candidates = rows([text + ' ' + marker for text in v3.VARIANTS] +
                              [v3.VARIANTS[0].replace('SQLite', 'PostgreSQL') + ' ' + marker])
            result = self.choose(candidates)
            self.assertEqual([r['id'] for r in result], ['1', '2', '3', '4', '5'])
            self.assertTrue(all(r['diversity']['same_source_near_duplicates'] == 0 for r in result))

    def test_original_order_regressions_full_penalty_and_limit_two(self):
        for texts in (v3.REVERSAL, v3.NEGATION, v3.NUMERIC):
            for version in VERSIONS:
                candidates = rows(texts)
                full = self.choose(candidates, version=version)
                self.assertEqual([r['id'] for r in full], ['1', '2', '3'])
                self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in full], [0, 0, 0])
                self.assertEqual([r['id'] for r in self.choose(candidates, 2, version)], ['1', '2'])

    def test_pr134_alias_ranking_and_metadata_remain_versioned(self):
        candidates = rows(('project uses sqlite3 db', 'project uses sqlite database',
                           'project uses postgresql database'))
        for version, ids, counts in (
                ('result-diversity-v1', ['1', '2', '3'], [0, 0, 0]),
                ('result-diversity-v2', ['1', '3', '2'], [0, 0, 1]),
                (v3.V3, ['1', '3', '2'], [0, 0, 1]),
                (V4, ['1', '3', '2'], [0, 0, 1])):
            result = self.choose(candidates, version=version)
            self.assertEqual([r['id'] for r in result], ids)
            self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in result], counts)
            self.assertTrue(all(r['diversity']['version'] == version for r in result))
            if version != V4:
                self.assertTrue(all('same_source_tied_inventory_results' not in r['diversity'] for r in result))

    def test_oversize_content_does_not_create_partial_inventory(self):
        for text in (' '.join(['word'] * 129), 'é' * 2100):
            result = self.choose(rows([text] * 4))
            self.assertTrue(all(r['diversity']['same_source_near_duplicates'] == 0 and
                                r['diversity']['same_source_tied_inventory_results'] == 0 for r in result))

    def test_version_metadata_and_default(self):
        for operation in ('search', 'search_hybrid'):
            versions = argument_schema(operation, 'diversity_policy')['properties']['version']['enum']
            self.assertEqual(versions, list(VERSIONS))
            for version in versions:
                self.assertEqual(diversity.validate_policy({'version': version}, 4)['version'], version)
        self.assertEqual(diversity.validate_policy({}, 4)['version'], 'result-diversity-v2')


class InventoryPublicRoutesTests(v3.ModifierPublicRoutesTests):
    """Inherit original ordered safety tests, adding v4 without altering v3."""
    def assert_relations(self, texts):
        # The inherited helper tests default/v1/v2/v3, including full penalties
        # and limit-two ordering. Add exactly those assertions for explicit v4.
        super().assert_relations(texts)
        for route, result in self.routes('project', {'version': V4}, 3):
            self.assertEqual([r['id'] for r in result], [str(uuid.UUID(int=i)) for i in range(1, 4)], route)
            self.assertEqual([r['diversity']['same_source_near_duplicates'] for r in result], [0, 0, 0], route)
            self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] and
                                r['diversity']['relative_relevance'] >= 0.5 for r in result))
        for route, result in self.routes('project', {'version': V4}, 2):
            self.assertEqual([r['id'] for r in result], [str(uuid.UUID(int=i)) for i in range(1, 3)], route)

    def observe_inventory(self, reliable=False):
        original = self.fact
        def seed(text, source='source:a', **kwargs):
            if reliable:
                text = text.replace('database replica', 'reliable database replica')
            return original(text, source, **kwargs)
        with patch.object(self, 'fact', seed):
            labels = self.fixture()
        with self.store._connection() as db:
            before = list(db.iterdump())
        report = {'fixture': 'reliable-modifier' if reliable else 'original-PR134', 'interfaces': {}}
        for version in VERSIONS:
            policy = {'version': version}
            full = dict(self.routes(policy=policy, limit=7))
            negatives = dict(self.routes('Cedar backup encryption key', policy=policy))
            for route, result in self.routes(policy=policy):
                groups = [labels[r['id']] for r in result]
                self.assertEqual({r['id'] for r in full[route]}, set(labels), route)
                self.assertTrue(all(r['diversity']['relative_relevance'] >= 0.5 for r in full[route]))
                self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] and
                                    r['diversity_evidence_citations'] for r in result))
                self.assertEqual(negatives[route], [])
                metric = dict(groups=groups, evidence_group_recall=len(set(groups)) / 4,
                              redundant_group_slots=len(groups) - len(set(groups)),
                              source_labels=len({r['source'] for r in result}),
                              unsupported_results=len(negatives[route]))
                report['interfaces'].setdefault(route, {})[version] = metric
                expected = 1.0 if version == V4 or (version == v3.V3 and not reliable) else 0.75
                self.assertEqual(metric['evidence_group_recall'], expected, (version, route, groups))
                self.assertEqual(metric['redundant_group_slots'], 0 if expected == 1.0 else 1)
                if version == V4:
                    self.assertEqual(groups, ['recovery', 'separate-label', 'replica-a', 'alternative'])
                    self.assertTrue(all(r['diversity']['same_source_near_duplicates'] == 0 for r in result))
            self.assertEqual(dict(self.routes(policy=policy)), dict(self.routes(policy=policy)))
        self.assertEqual(dict(self.routes()), dict(self.routes(policy={'version': 'result-diversity-v2'})))
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)
        for observations in report['interfaces'].values():
            old, new = observations['result-diversity-v2'], observations[V4]
            observations['delta_v4_minus_v2'] = {key: new[key] - old[key] for key in
                ('evidence_group_recall', 'redundant_group_slots', 'source_labels', 'unsupported_results')}
        return report

    def test_original_fixture_v4_acceptance(self):
        self.observe_inventory()

    def test_reliable_modifier_v4_acceptance(self):
        self.observe_inventory(reliable=True)


class V4SecurityCompatibilityTests(v3.V3SecurityCompatibilityTests):
    def routes(self, query='Cedar backup', **kwargs):
        args = dict(query=query, diversity_policy={'version': V4}, principal=self.principal, **kwargs)
        yield self.store.search(**args)
        yield self.store.search_hybrid(**args)
        args.pop('principal')
        for op in ('search', 'search_hybrid'):
            yield self.service.dispatch(op, args, principal=self.principal)['results']

    def test_duplicates_do_not_crowd_independent_evidence_and_distinct_fact(self):
        for i in range(8):
            self.fact('Cedar backup uses SQLite reliable durable local storage replica' + '.' * (i + 1))
        independent = self.fact('Cedar backup uses SQLite reliable durable local storage replica', 'source:b')
        distinct = self.fact('Cedar backup recovery requires offline checksum validation')
        for result in self.routes(limit=3):
            self.assertTrue({independent['id'], distinct['id']} <= {r['id'] for r in result})
            self.assertTrue(all(r['diversity']['version'] == V4 for r in result))
            self.assertTrue(all(r['citation'] and r['query_support_evidence_ids'] for r in result))

    def test_v3_unchanged_negative_corpus(self):
        # Reuse the unchanged negative corpus assertions with only policy v4.
        with patch.object(v3, 'V3', V4):
            super().test_v3_unchanged_negative_corpus()


class V4WitnessGateTests(base.DiversityWitnessGateTests):
    def routes(self):
        for search in base.test_query_support.QuerySupportTests.routes(self):
            yield lambda query, search=search, **kw: search(query, diversity_policy={'version': V4}, **kw)


def observed_report():
    observations = []
    for reliable in (False, True):
        case = InventoryPublicRoutesTests()
        case.setUp()
        try:
            observations.append(case.observe_inventory(reliable))
        finally:
            case.doCleanups()
    return {'version': 'diversity-inventory-evaluation-v4',
            'semantic_equivalence': 'not_inferred', 'publisher_independence': 'not_verified',
            'observations': observations}


if __name__ == '__main__':
    unittest.main()
