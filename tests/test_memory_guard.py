import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from evaluation.memory_guard import evaluate, measure, receipt_version, check_isolation


class GuardTests(unittest.TestCase):
    def test_targets_and_missing_evidence(self):
        g = evaluate({'store_ms': [40]*19+[999], 'search_ms': [151]*20,
                      'abstain': [True]*49+[False], 'exact': [True, False],
                      'paraphrase': [True]*19+[False], 'current': [True]*99+[False]})
        self.assertEqual(g['store_ms']['p95'], 40)
        self.assertTrue(g['store_ms']['pass'])
        self.assertFalse(g['search_ms']['pass'])
        self.assertTrue(g['abstain']['pass'])
        self.assertTrue(g['paraphrase']['pass'])
        self.assertFalse(g['exact']['pass'])
        self.assertFalse(g['current']['pass'])
        self.assertIsNone(g['restore']['pass'])
        self.assertIsNone(g['isolation']['pass'])
        with self.assertRaises(ValueError):
            evaluate({'search_ms': [float('nan')]})
        with self.assertRaises(ValueError):
            evaluate({'exact': ['false']})

    def test_unconfigured_must_not_bind(self):
        class Leaky:
            def create_memory_store(self, **options):
                return object()
        with self.assertRaises(RuntimeError):
            check_isolation(Leaky())

    def test_hashes(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            files = {}
            for path in ('__init__.py', 'authority_client.py', 'hermes_authority_store.py', 'plugin.yaml', 'authority.json'):
                (root/path).write_bytes(b'test')
                files[path] = hashlib.sha256(b'test').hexdigest()
            (root/'.palimpsest-ownership.json').write_text(json.dumps({'files':files, 'version':'0.18.0'}))
            self.assertEqual(receipt_version(root), '0.18.0')
            (root/'__init__.py').write_bytes(b'drift')
            with self.assertRaises(RuntimeError):
                receipt_version(root)

    def test_no_memory_contents_in_telemetry(self):
        class Client:
            def health(self, write=False):
                return {'memory_backend':'opensearch', 'status':'ok','authoritative': True}
            def search_hybrid(self, q, **kw):
                return {'results':[{'content':q}] if q=='private entry' else []}
        class Store:
            memory_entries = ['private entry']
            user_entries = []
            memory_char_limit = user_char_limit = 100
            def _authority(self):
                return Client()
        result = measure(Store, 3)
        self.assertNotIn('private entry', json.dumps(result))
        self.assertEqual(result['scores']['exact']['n'], 1)
        self.assertTrue(result['scores']['abstain']['pass'])
        self.assertIsNone(result['scores']['paraphrase']['pass'])
