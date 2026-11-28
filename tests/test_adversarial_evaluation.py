"""Synthetic contract checks, not live privacy or usefulness evidence."""
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from evaluation.adversarial import DEFAULT_CORPUS, run, validate_corpus
from evaluation.offline import isolated_environment
from palimpsest.store import Store


class AdversarialEvaluationTests(unittest.TestCase):
    def test_versioned_cases_cover_required_hazards_and_positive_controls(self):
        corpus = validate_corpus(json.loads(DEFAULT_CORPUS.read_text()))
        self.assertEqual(corpus['version'], 'adversarial-v1')
        self.assertEqual(hashlib.sha256(DEFAULT_CORPUS.read_bytes()).hexdigest(),
                         'b64d1c150b9d116a557446d427d8b992327eede47d7e7f274816af22359012e6')
        self.assertTrue({'source_changed', 'unresolved_authority', 'other_principal',
                         'secret', 'tombstone'} <= {c['hazard'] for c in corpus['cases']})
        self.assertTrue(any(not c['expected_abstention'] for c in corpus['cases']))
        bad = copy.deepcopy(corpus)
        bad['cases'] = [c for c in bad['cases'] if c['expected_abstention']]
        with self.assertRaises(ValueError):
            validate_corpus(bad)
        for value in (1, 'true', None):
            bad = copy.deepcopy(corpus); bad['cases'][0]['expected_abstention'] = value
            with self.assertRaises(ValueError):
                validate_corpus(bad)

    def test_real_isolated_retrieval_and_safe_typed_explanations(self):
        report = run()
        self.assertTrue(report['passed'], report)
        self.assertEqual(report['errors'], 0)
        self.assertEqual(len(report['dataset_sha256']), 64)
        self.assertEqual(len(report['rows']), report['case_count'] * 5)
        for row in report['rows']:
            self.assertTrue(row['passed'], row)
            if row['expected_abstention'] and row['interface'].startswith('service.'):
                self.assertEqual(row['retrieval_status'], 'insufficient_evidence')
                self.assertEqual(row['abstention_reason'], 'no_eligible_evidence')
        text = json.dumps(report)
        for case in json.loads(DEFAULT_CORPUS.read_text())['cases']:
            self.assertNotIn(case['content'], text)
            self.assertNotIn(case['query'], text)
        self.assertIsNone(report['user_usefulness'])

    def test_failure_and_all_abstaining_retriever_cannot_pass(self):
        with patch.object(Store, 'search', side_effect=RuntimeError('SECRET_CONTENT')):
            report = run()
        self.assertFalse(report['passed'])
        self.assertGreater(report['errors'], 0)
        self.assertNotIn('SECRET_CONTENT', json.dumps(report))
        self.assertTrue(all(not row['passed'] for row in report['rows'] if 'error' in row))
        with patch.object(Store, 'search', return_value=[]):
            self.assertFalse(run()['passed'])

    def test_environment_unsets_remote_embeddings_blocks_network_and_restores(self):
        hostile = {'REMOTE_GPU_EMBEDDING_URL': 'http://127.0.0.1:1',
                   'PALIMPSEST_EMBEDDING_ENABLED': '1', 'PALIMPSEST_SUPPORT_THRESHOLD': '.99'}
        with patch.dict(os.environ, hostile):
            with isolated_environment():
                self.assertNotIn('REMOTE_GPU_EMBEDDING_URL', os.environ)
                self.assertEqual(os.environ['PALIMPSEST_EMBEDDING_ENABLED'], '0')
                with self.assertRaisesRegex(RuntimeError, 'offline evaluation'):
                    socket.create_connection(('127.0.0.1', 1))
            self.assertTrue(all(os.environ[k] == v for k, v in hostile.items()))


if __name__ == '__main__':
    unittest.main()
