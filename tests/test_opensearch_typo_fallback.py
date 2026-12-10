import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.typo_fallback import Work, variants
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class OpenSearchTypoFallbackTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.provider = Embeddings()
        self.store = OpenSearchAuthority(self.backend, self.provider, 'vm', 'default')
        self.store.initialize()

    def test_private_current_boundary_uses_exact_then_admitted_single_edit(self):
        good = self.store.remember('Cedar backup uses SQLite', 'test', request_id='good')['id']
        exact = self.store.remember('Cedar bakcup uses SQLite', 'test', request_id='exact')['id']
        good_hit = self.backend.documents[good]
        exact_hit = self.backend.documents[exact]
        # Native phase returns an exact lexical candidate, but authority rejects it.
        bad_exact = dict(exact_hit, _source=dict(exact_hit['_source'], state='forgotten'))
        with (patch.object(self.store, '_hits', side_effect=[{exact: (1, exact_hit['_seq_no'], exact_hit['_primary_term'])},
                                                           {good: (1, good_hit['_seq_no'], good_hit['_primary_term'])}]),
              patch.object(self.store, '_recall_docs', side_effect=[[bad_exact], [good_hit], [good_hit]])):
            rows = self.store._search_typo_current('Cedar bakcup', {'terms': ['bakcup']})
        self.assertEqual([row['id'] for row in rows], [good])
        self.assertEqual(rows[0]['retrieval_method'], 'bounded-typo-fallback')
        self.assertEqual(rows[0]['typo_retrieval']['version'], 'typo-fallback-v1')

    def test_native_policy_rejects_sql_budget_option(self):
        with self.assertRaisesRegex(ValueError, 'max_sql_steps'):
            self.store._search_typo_current('Cedar bakcup', {'terms': ['bakcup'], 'max_sql_steps': 10})

    def test_fallback_expands_only_selected_term_and_keeps_native_hit_cap(self):
        term = 'a' * 24
        with patch.object(self.store, '_hits', return_value={}) as hits:
            self.assertEqual(self.store._search_typo_current(
                f'Cedar {term} SQLite', {'terms': [term], 'candidate_limit': 7}), [])
        exact, fallback = [call.args for call in hits.call_args_list]
        self.assertEqual((exact[1], fallback[1]), (8, 8))
        exact_clauses, fallback_clauses = (args[0]['bool']['must'] for args in (exact, fallback))
        self.assertEqual(len(fallback_clauses), 3)
        self.assertIn('match', exact_clauses[1])
        self.assertEqual(fallback_clauses[::2], exact_clauses[::2])
        forms = variants(term, Work(1_000_000))
        self.assertEqual(fallback_clauses[1], {'terms': {'content': forms}})
        self.assertGreater(len(forms), 1024)

    def test_future_exact_candidate_cannot_suppress_current_fallback(self):
        current = self.store.remember('Cedar backup uses SQLite', 'fixture', t_valid='2000-01-01T00:00:00Z')
        self.store.remember('Cedar bakcup uses SQLite', 'fixture', t_valid='2999-01-01T00:00:00Z')
        rows = self.store._search_typo_current('Cedar bakcup', {'terms': ['bakcup']})
        self.assertEqual([(row['id'], row['retrieval_method']) for row in rows],
                         [(current['id'], 'bounded-typo-fallback')])

    def test_late_correction_invalidates_exact_candidate_and_allows_fallback(self):
        exact = self.store.remember('Cedar bakcup uses SQLite', 'fixture')['id']
        fallback = self.store.remember('Cedar backup uses SQLite', 'fixture')['id']
        request = self.backend._request
        changed = False

        def mutate_after_first_readback(method, path, body=None, **kwargs):
            nonlocal changed
            result = request(method, path, body, **kwargs)
            if path.startswith('/_mget?') and not changed:
                changed = True
                self.store.correct(exact, 'Cedar restoration uses SQLite', 'fixture:corrected', 1)
            return result

        with patch.object(self.backend, '_request', side_effect=mutate_after_first_readback):
            rows = self.store._search_typo_current('Cedar bakcup', {'terms': ['bakcup']})
        self.assertTrue(changed)
        self.assertEqual([(row['id'], row['revision'], row['retrieval_method']) for row in rows],
                         [(fallback, 1, 'bounded-typo-fallback')])


if __name__ == '__main__':
    unittest.main()
