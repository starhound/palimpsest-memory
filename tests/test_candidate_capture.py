"""Explicit receipt-bound candidate capture replaces the Mem0 extractor.

Security assertions carried over from the retired suite: candidates are
proposals only (never authoritative facts), redaction precedes persistence,
immutable source evidence is written through the Store receipt API, provider
failure cannot enqueue anything (there is no provider), replay is protected and
bounds are enforced.  New: there is no model, no network and no semantic guess.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.candidate_capture import EXTRACTOR_VERSION, propose_candidates
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class CandidateCaptureTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.td.name) / 'capture.sqlite3', namespace='ns', workspace='ws')
        self.owner = Identity('owner', 'deploy', 'ws')

    def tearDown(self):
        self.td.cleanup()

    def test_candidates_only_never_authoritative_facts(self):
        result = propose_candidates(self.store, 'User said they prefer tea and live in Lisbon', 'conv-1:turn-7',
                                    ['prefers tea', 'lives in Lisbon'], principal=self.owner)
        self.assertEqual((result['status'], result['enqueued_count'], result['model_used']), ('ok', 2, 'none'))
        self.assertEqual(result['extractor'], EXTRACTOR_VERSION)
        self.assertEqual(self.store.list_facts(), [])
        rows = self.store.candidate_list()
        self.assertEqual({r['content'] for r in rows}, {'prefers tea', 'lives in Lisbon'})
        self.assertTrue(all(r['source'] == 'explicit:conv-1:turn-7' for r in rows))
        for row in rows:
            provenance = json.loads(row['provenance'])
            self.assertEqual(provenance['source_turn_id'], result['source_turn_id'])
            self.assertEqual(provenance['extractor'], EXTRACTOR_VERSION)
        evidence = self.store.source_turn_inspect(result['source_turn_id'])
        self.assertEqual(evidence['extractor_version'], EXTRACTOR_VERSION)

    def test_redaction_precedes_persistence_and_secret_bearing_facts_are_dropped(self):
        secret = 'sk-' + 'A' * 40
        result = propose_candidates(self.store, f'My API key is {secret} and my name is Ada', 'conv-2:turn-1',
                                    ['name is Ada', f'api key {secret}'])
        self.assertEqual((result['enqueued_count'], result['skipped_redacted']), (1, 1))
        with self.store._connection() as db:
            dump = '\n'.join(db.iterdump())
        self.assertNotIn(secret, dump)
        self.assertEqual([r['content'] for r in self.store.candidate_list()], ['name is Ada'])

    def test_replay_is_idempotent_per_scope_session_source_and_fact(self):
        first = propose_candidates(self.store, 'synthetic prose', 'conv-3:turn-1', ['fact one', 'fact two'])
        second = propose_candidates(self.store, 'synthetic prose', 'conv-3:turn-1', ['fact one', 'fact two'])
        self.assertEqual([c['id'] for c in first['candidates']], [c['id'] for c in second['candidates']])
        self.assertEqual(len(self.store.candidate_list()), 2)
        other = Store(self.store._path, namespace='ns', workspace='other')
        propose_candidates(other, 'synthetic prose', 'conv-3:turn-1', ['fact one'])
        self.assertEqual(len(self.store.candidate_list()), 2)
        self.assertEqual(len(other.candidate_list()), 1)

    def test_bounds_and_types_are_enforced_before_any_write(self):
        cases = [
            dict(content='', source='s', facts=['x']), dict(content='x' * 32769, source='s', facts=['x']),
            dict(content='c', source='', facts=['x']), dict(content='c', source='s', facts=[]),
            dict(content='c', source='s', facts=['x'] * 101), dict(content='c', source='s', facts=['']),
            dict(content='c', source='s', facts=[42]), dict(content='c', source='s', facts='not a list'),
            dict(content='c', source='s', facts=['x'], category=''),
        ]
        for case in cases:
            with self.subTest(case=str(case)[:60]), patch.object(self.store, 'ingest_turn') as ingest:
                with self.assertRaises(ValueError):
                    propose_candidates(self.store, **case)
                ingest.assert_not_called()
        self.assertEqual(self.store.candidate_list(), [])

    def test_service_operation_contract_and_no_network(self):
        service = Service(self.store)
        with patch('socket.socket.connect', side_effect=AssertionError('no network')), \
             patch('subprocess.run', side_effect=AssertionError('no subprocess')):
            result = service.dispatch('candidate_propose_batch', {'content': 'synthetic prose', 'source': 'conv-4:turn-1', 'facts': ['explicit fact']})
        self.assertEqual(result['enqueued_count'], 1)
        with self.assertRaises(ValueError) as refused:
            service.dispatch('candidate_propose_batch', {'content': 'x', 'source': 's', 'facts': ['f'], 'mock_extraction': True})
        self.assertEqual(str(refused.exception), 'unsupported capture argument')
        with self.assertRaises(ValueError):
            service.dispatch('candidate_propose_batch', {'content': 'x', 'source': 's'})
        # Explicit batch proposals are source-linked siblings of the receipt, exactly
        # like the retired Mem0 extractor's output: they are reviewable but the
        # approval evidence fence refuses direct promotion (docs/core-acceptance-audit.md).
        inspected = service.dispatch('candidate_inspect', {'id': result['candidates'][0]['id']})
        self.assertEqual(inspected['status'], 'pending')
        with self.assertRaisesRegex(PermissionError, 'candidate evidence not available'):
            service.dispatch('candidate_approve', {'id': result['candidates'][0]['id']})
        self.assertEqual(self.store.list_facts(), [])


if __name__ == '__main__':
    unittest.main()
