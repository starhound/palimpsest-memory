import unittest
from tests import test_coding_tools

class CodingEvaluationTests(unittest.TestCase):
    setUp=test_coding_tools.CodingToolsTests.setUp
    def test_paired_benchmark_real_snapshot_and_evidence_gates(self):
        from palimpsest.coding_evaluation import run_evaluation
        corpus={'version':'fixture-v1','cases':[{'id':'greet','query':'greet','expected_paths':['app.py','test_app.py'],'expected_tests':['test_app.py'],'required_symbol':'greet'},{'id':'unknown','query':'quasarFlux','expected_paths':[],'expected_tests':[],'required_symbol':None}]}
        report=run_evaluation(str(self.repo),corpus=corpus)
        self.assertEqual(report['case_count'],2)
        self.assertEqual(len(report['rows']),4)
        self.assertEqual(report['gates']['stale_snippets'],0)
        self.assertEqual(report['gates']['scope_leaks'],0)
        self.assertEqual(report['gates']['evidence_hash_mismatches'],0)
        self.assertTrue(report['source_commit'])
        self.assertTrue(report['corpus_sha256'])
        self.assertTrue(report['passed'])
