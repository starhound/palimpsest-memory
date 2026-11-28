"""Issue #217 reviewed lexical alias pack counterexamples."""
import unittest
from dataclasses import FrozenInstanceError

from palimpsest.lexical_alias_packs import PACKS
from tests import test_temporal_expiry_parity as expiry
from tests.test_temporal_intervals import repair_fixture


class GitWorktreeAliasPackTests(unittest.TestCase):
    setUp = expiry.TemporalExpiryParityTests.setUp
    _fact = expiry.TemporalExpiryParityTests._fact

    policy = {'version': 'git-working-tree-v1', 'aliases': ['git-working-tree']}

    def test_explicit_pack_recalls_only_bounded_contextual_alias(self):
        row = self.store.remember('Git working tree cleanup preserves tracked files', 'fixture',
                                  t_valid='2026-01-02T00:00:00Z')
        repair_fixture(self, self.store, row)
        query = 'git worktree cleanup'
        self.assertEqual(self.store.search(query), [])
        results = self.store.search(query, expansion_policy=self.policy, resolve=False)
        self.assertEqual([item['id'] for item in results], [row['id']])
        metadata = results[0]['expansion_retrieval']
        self.assertEqual(metadata['version'], 'git-working-tree-v1')
        self.assertEqual(metadata['aliases'], ['git-working-tree'])
        self.assertEqual(metadata['context_terms'], ['git'])
        self.assertEqual(metadata['literal_exclusions'], [
            'quoted_text', 'path', 'identifier', 'case_sensitive', 'negation'])
        self.assertEqual(metadata['max_expansions'], 1)
        self.assertTrue(metadata['fallback_attempted'])
        response = self.service.dispatch('search_hybrid', {
            'query': query, 'expansion_policy': self.policy, 'resolve': False})
        self.assertEqual([item['id'] for item in response['results']], [row['id']])
        self.assertEqual(response['expansion_retrieval']['version'], 'git-working-tree-v1')

    def test_ambiguous_case_sensitive_literal_negated_and_unrelated_queries_refuse(self):
        for query in ('worktree cleanup', 'git branch cleanup', 'git WORKTREE cleanup',
                      'git not worktree cleanup', 'git "worktree" cleanup',
                      'git src/working-tree cleanup', 'git worktree and git working tree cleanup'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.store.search(query, expansion_policy=self.policy)
        with self.assertRaises(ValueError):
            self.store.search('git worktree cleanup', expansion_policy={
                'version': 'git-working-tree-v1', 'aliases': ['other']})

    def test_quoted_path_and_negated_evidence_are_not_expanded(self):
        texts = ('Git "working tree" cleanup preserves tracked files',
                 'Git /src/working tree cleanup preserves tracked files',
                 'Git does not support working tree cleanup')
        for text in texts:
            row = self.store.remember(text, 'fixture', t_valid='2026-01-02T00:00:00Z')
            repair_fixture(self, self.store, row)
        self.assertEqual(self.store.search('git worktree cleanup', expansion_policy=self.policy), [])

    def test_pack_registry_is_immutable_and_existing_defaults_remain_unchanged(self):
        with self.assertRaises(TypeError):
            PACKS['unreviewed'] = PACKS['git-working-tree-v1']
        with self.assertRaises(FrozenInstanceError):
            PACKS['git-working-tree-v1'].forms = ('unreviewed',)
        self.assertEqual(PACKS['query-expansion-v1'].alias_id, 'postgres-engine')
        self.assertEqual(PACKS['query-expansion-v2'].alias_id, 'workflow-next-action')
        self.assertEqual(self.store.search('git worktree cleanup'), [])


if __name__ == '__main__':
    unittest.main()
