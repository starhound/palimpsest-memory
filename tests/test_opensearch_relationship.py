"""Offline contract for the unbound current relationship evaluator."""
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.store import Store, extract_entities

QUERY = 'Atlas owner manager role'
TEXTS = ('Atlas owner is Mira', 'Mira member of Platform', 'Platform manager role is Dana')
NAMESPACE, WORKSPACE = 'synthetic', 'relationship'


class SQLiteRelationshipFixtureTests(unittest.TestCase):
    def test_current_hybrid_fixture_works_with_derived_labels(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic', 'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'REMOTE_GPU_EMBEDDING_URL': '', 'LANGFUSE_ENABLED': '0',
        }), patch.object(Store, '_now', return_value='2026-11-01T00:00:00Z'):
            store = Store(Path(tmp) / 'relationship.sqlite3', namespace=NAMESPACE, workspace=WORKSPACE)
            ids = []
            for content in TEXTS:
                row = store.remember(content, 'evaluation:fixture', category='general',
                                     t_valid='2026-01-02T00:00:00Z')
                store.provenance_repair(row['id'], source_ref='tests/test_opensearch_relationship.py',
                                        user_confirmed=True)
                ids.append(row['id'])
            reader = Identity('reader', 'offline', WORKSPACE)
            self.assertEqual(store.search_hybrid(QUERY, limit=10, resolve=False, principal=reader), [])
            for prefetch in (False, True):
                with self.subTest(prefetch=prefetch):
                    rows = store.search_hybrid(QUERY, limit=10, resolve=False, principal=reader,
                                               relationship_policy={}, prefetch=prefetch)
                    self.assertEqual([row['id'] for row in rows], ids)
                    chain = rows[0]['relationship_chain']
                    self.assertEqual(chain['revision_ids'], ids)
                    self.assertEqual([edge['entity'] for edge in chain['edges']], ['Mira', 'Platform'])
                    self.assertEqual([citation['revision_id'] for citation in chain['citations']], ids)
                    self.assertTrue(chain['evidence_complete_in_response'])


class OpenSearchRelationshipCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from palimpsest import opensearch_relationship
        cls.core = opensearch_relationship

    def witness(self, ident, text, keys=None):
        if keys is None:
            keys = tuple(entity.casefold() for entity in extract_entities(text))
        return self.core.AdmittedCurrentWitness(ident, NAMESPACE, WORKSPACE, text, keys)

    def fixture(self):
        return tuple(self.witness(ident, text) for ident, text in zip(('a', 'b', 'c'), TEXTS, strict=True))

    def recall(self, witnesses, query=QUERY, *, policy=None, **kwargs):
        return self.core.recall_relationships(query, witnesses, namespace=NAMESPACE, workspace=WORKSPACE,
                                              policy={} if policy is None else policy, **kwargs)

    def test_ordered_current_witness(self):
        a, b, c = self.fixture()
        result = self.recall([c, a, b])
        self.assertEqual(result.result_ids, ('a', 'b', 'c'))
        self.assertEqual(len(result.chains), 1)
        chain = result.chains[0]
        self.assertEqual(chain.witness_ids, ('a', 'b', 'c'))
        self.assertEqual(chain.bridges, ('mira', 'platform'))
        self.assertEqual(chain.supported_clauses, (0,))
        self.assertFalse(result.truncation_reasons)

    def test_no_pooled_siblings_or_reused_bridge(self):
        a, _, _ = self.fixture()
        b = self.witness('b', 'Mira manager is Dana')
        c = self.witness('c', 'Mira role is Operator')
        self.assertEqual(self.recall([a, b, c], policy={'max_hops': 3}).chains, ())

    def test_siblings_cannot_pool_terms_by_revisiting_seed(self):
        a = self.witness('a', 'Atlas owner is Mira with Ellis and Nora')
        b = self.witness('b', 'Mira manager reports to Ellis')
        c = self.witness('c', 'Nora role is Operator')
        self.assertEqual(self.recall([a, b, c], policy={'max_hops': 3}).chains, ())

    def test_extension_reports_only_newly_supported_clauses(self):
        result = self.recall(self.fixture(), 'Who owns Atlas and which member manager role?')
        self.assertEqual([(chain.witness_ids, chain.supported_clauses) for chain in result.chains],
                         [(('a',), (0,)), (('a', 'b', 'c'), (1,))])

    def test_literal_labels_required_on_both_sides(self):
        a, b, c = self.fixture()
        for rows in (
            [replace(a, content='Atlas owner is Mirabelle'), b, c],
            [a, replace(b, content='Mira-Other member of Platform'), c],
            [a, replace(b, content='Mira member of Other.Platform'), c],
            [a, b, replace(c, content='Unrelated manager role is Dana')],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(self.recall(rows).chains, ())
        a = replace(a, content='Atlas owner is Mira West', entity_keys=('atlas', 'mira west'))
        b = replace(b, content='Mira of West is on Platform', entity_keys=('mira west', 'platform'))
        self.assertEqual(self.recall([a, b, c]).chains, ())
        b = replace(b, content='MIRA WEST is on Platform.')
        self.assertEqual(self.recall([a, b, c]).result_ids, ('a', 'b', 'c'))

    def test_missing_terms_or_ungrounded_subject(self):
        a, b, c = self.fixture()
        duplicate_anchor = self.witness('second', 'Atlas owner is Taylor')
        for query, rows in ((QUERY + ' rotation deadline', [a, b, c]),
                            ('Unknown owner manager role', [a, b, c]),
                            (QUERY, [a, b, c, duplicate_anchor])):
            with self.subTest(query=query):
                self.assertEqual(self.recall(rows, query).chains, ())
        self.assertEqual(self.recall([a, b, c], candidates_truncated=True).chains, ())
        self.assertEqual(self.recall([a, b, c], 'Atlas owner', candidates_truncated=True).result_ids, ('a',))

    def test_direct_support_survives_zero_hops_and_ambiguous_anchor(self):
        a, b, c = self.fixture()
        second = self.witness('second', 'Atlas owner is Taylor')
        for policy in ({}, {'max_hops': 0}):
            result = self.recall([a, b, c, second], 'Atlas owner', policy=policy)
            self.assertEqual(result.result_ids, ('a', 'second'))
            self.assertEqual([chain.witness_ids for chain in result.chains], [('a',), ('second',)])
        self.assertEqual(self.recall([a, b, c], policy={'max_hops': 0}).chains, ())

    def test_scope_and_admission_are_not_inferred_from_keys(self):
        a, b, c = self.fixture()
        for rows in ([a, c], [a, replace(b, namespace='elsewhere'), c],
                     [a, replace(b, workspace='elsewhere'), c]):
            with self.subTest(rows=rows):
                self.assertEqual(self.recall(rows).chains, ())
        with self.assertRaises(TypeError):
            self.recall([a, {'id': 'b', 'content': b.content}, c])
        with self.assertRaises(ValueError):
            self.recall([a, b, replace(b, content='Mira pending revision on Platform'), c])

    def test_budget_exhaustion_never_emits_partial_support(self):
        for policy, reason, counter in (
            ({'max_work': 1}, 'work_limit', 'work'),
            ({'max_expansions': 1}, 'expansion_limit', 'expansions'),
            ({'max_hops': 1}, 'hop_limit', None),
        ):
            with self.subTest(policy=policy):
                result = self.recall(self.fixture(), policy=policy)
                self.assertEqual(result.chains, ())
                self.assertEqual(result.result_ids, ())
                self.assertIn(reason, result.truncation_reasons)
                if counter:
                    self.assertEqual(getattr(result, counter), 1)

    def test_work_cap_does_not_pull_an_extra_candidate(self):
        def candidates():
            yield self.fixture()[0]
            self.fail('witness iterator read past the work cap')

        result = self.recall(candidates(), 'Atlas owner', policy={'max_work': 1})
        self.assertEqual(result.result_ids, ('a',))
        self.assertEqual(result.truncation_reasons, ('work_limit',))

    def test_result_cap_preserves_the_complete_support_packet(self):
        for result in (self.recall(self.fixture(), limit=1),
                       self.recall(self.fixture(), policy={'max_results': 1})):
            self.assertEqual(result.result_ids, ('a',))
            self.assertEqual(result.chains[0].witness_ids, ('a', 'b', 'c'))
            self.assertIn('result_limit', result.truncation_reasons)

    def test_refuses_unsupported_policy_before_reading_input(self):
        def unreadable():
            self.fail('invalid policy consumed witness input')
            yield

        for policy in (False, [], {'max_hops': True}, {'max_hops': 4}, {'max_expansions': 0},
                       {'max_work': 4097}, {'max_results': 65}, {'max_sql_steps': 1},
                       {'subject_id': 'a'}, {'version': 'relationship-interval-v1'}, {'version': []}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                self.recall(unreadable(), policy=policy)


if __name__ == '__main__':
    unittest.main()
