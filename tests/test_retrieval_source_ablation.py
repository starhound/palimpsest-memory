import unittest

from benchmarks.bench_authority_retrieval_heldout import classify_candidate_source


class RetrievalSourceAblationTests(unittest.TestCase):
    def test_classifies_existing_ordinary_candidate_generation_queries(self):
        self.assertEqual(classify_candidate_source({'bool': {'must': [{'match': {'content': 'x'}}]}}), 'lexical')
        self.assertEqual(classify_candidate_source({'knn': {'vector': {'k': 3}}}), 'vector')
        self.assertEqual(classify_candidate_source({'bool': {'must': [{'terms': {'entity_keys': ['mira']}}]}}), 'entity')

    def test_does_not_mislabel_bsc_scoring_as_candidate_generation(self):
        self.assertIsNone(classify_candidate_source({'bool': {'filter': [{'term': {'state': 'active'}}]}}))


if __name__ == '__main__':
    unittest.main()
