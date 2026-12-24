"""Regression coverage for durable OpenSearch conflict receipts."""
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_conflict_resolution import OpenSearchConflictResolution
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ConflictResolutionReceiptRegressionTests(unittest.TestCase):
    def setUp(self):
        self.authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default',
                                             conflict_resolution=True)
        self.authority.initialize()
        self.left = self.authority.remember('First synthetic claim', 'source-a')['id']
        self.right = self.authority.remember('Second synthetic claim', 'source-b')['id']
        self.resolver = OpenSearchConflictResolution(self.authority)
        self.hashes = {key: value['evidence_hash'] for key, value in
                       self.resolver.explain(self.left, self.right)['source_evidence'].items()}
        self.args = dict(left=self.left, right=self.right, winner=self.left,
                         authority='reviewer', confirmed=True, reason='reviewed',
                         citations=['fixture'], source_hashes=self.hashes, actor='tester')

    def test_non_conflict_initialize_does_not_require_conflict_mapping_fields(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        authority.initialize()
        self.assertNotIn('conflict_receipts', authority.backend.mapping['properties'])

    def test_prior_conflict_meta_is_rejected_for_non_conflict_schema(self):
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        authority.initialize()
        authority.backend.mapping['_meta']['schema'] = 'palimpsest-authority-v4-conflict'
        with self.assertRaisesRegex(ValueError, 'schema, model or scope'):
            authority.verify()

    def test_v4_conflict_mapping_upgrades_only_during_explicit_initialization(self):
        mapping = self.authority.backend.mapping
        mapping['properties'].pop('conflict_receipts')
        mapping['_meta']['schema'] = 'palimpsest-authority-v4-conflict'
        with self.assertRaisesRegex(RuntimeError, 'requires --initialize-authority'):
            self.authority.verify()
        self.authority.initialize()
        self.assertIn('conflict_receipts', self.authority.backend.mapping['properties'])
        self.assertEqual(self.authority.backend.mapping['_meta']['schema'],
                         'palimpsest-authority-v5-conflict-receipts')

    def test_v4_event_window_is_seeded_into_receipts_before_next_write(self):
        original = self.resolver.resolve(**self.args, request_id='retained-old')
        retained_ids = {'retained-old'}
        for number in range(31):
            request_id = f'v4-{number}'
            self.resolver.resolve(**{**self.args, 'winner': self.right if number % 2 else self.left},
                                  request_id=request_id)
            retained_ids.add(request_id)
        for ident in (self.left, self.right):
            doc = self.authority._read(ident)
            row = dict(doc['_source'])
            row.pop('conflict_receipts')
            self.authority._write(ident, row, doc)
        latest = self.resolver.resolve(**{**self.args, 'winner': self.right}, request_id='after-v4')
        for ident in (self.left, self.right):
            ledger = self.authority._read(ident)['_source']['conflict_receipts']
            self.assertEqual(retained_ids | {'after-v4'}, {item['request_id'] for item in ledger})
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        replay = self.resolver.resolve(**self.args, request_id='retained-old')
        self.assertEqual(replay['event_id'], original['event_id'])
        self.assertNotEqual(latest['event_id'], replay['event_id'])
        self.assertEqual([self.authority._read(ident) for ident in (self.left, self.right)], before)

    def test_old_replay_does_not_revert_newer_decision(self):
        first = self.resolver.resolve(**self.args, request_id='first')
        for ident in (self.left, self.right):
            public = self.authority.inspect(ident)
            self.assertNotIn('conflict_receipts', public)
            self.assertNotIn('source_snapshot', public)
        later = self.resolver.resolve(**{**self.args, 'winner': self.right}, request_id='later')
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        replay = self.resolver.resolve(**self.args, request_id='first')
        after = [self.authority._read(ident) for ident in (self.left, self.right)]
        self.assertEqual(replay['event_id'], first['event_id'])
        self.assertNotEqual(first['event_id'], later['event_id'])
        self.assertEqual(after, before)

    def test_old_replay_survives_32_event_history_eviction(self):
        first = self.resolver.resolve(**self.args, request_id='first')
        for number in range(33):
            self.resolver.resolve(**{**self.args, 'winner': self.right if number % 2 else self.left},
                                  request_id=f'later-{number}')
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        self.assertTrue(all(len(doc['_source']['conflict_events']) == 32 for doc in before))
        replay = self.resolver.resolve(**self.args, request_id='first')
        after = [self.authority._read(ident) for ident in (self.left, self.right)]
        self.assertEqual(replay['event_id'], first['event_id'])
        self.assertEqual(after, before)

    def test_replay_with_changed_payload_refuses_without_mutation(self):
        first = self.resolver.resolve(**self.args, request_id='first')
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        with self.assertRaisesRegex(ValueError, 'replay conflict'):
            self.resolver.resolve(**{**self.args, 'winner': self.right}, request_id='first')
        self.assertEqual([self.authority._read(ident) for ident in (self.left, self.right)], before)
        self.assertTrue(first['event_id'])

    def test_partial_write_replay_completes_only_untouched_peer(self):
        self.authority.remember('Unrelated shard sequence advance', 'unrelated-source')
        original = self.authority._write
        writes = 0

        def write_then_lose_ack(*args, **kwargs):
            nonlocal writes
            result = original(*args, **kwargs)
            writes += 1
            if writes == 1:
                raise RuntimeError('synthetic lost acknowledgement')
            return result

        with patch.object(self.authority, '_write', side_effect=write_then_lose_ack):
            with self.assertRaisesRegex(RuntimeError, 'lost acknowledgement'):
                self.resolver.resolve(**self.args, request_id='partial')
        left = self.authority._read(self.left)['_source']
        right = self.authority._read(self.right)['_source']
        receipt = left['conflict_receipts'][0]
        self.assertGreater(self.authority._read(self.left)['_seq_no'],
                           receipt['write_versions'][self.left]['seq_no'] + 1)
        self.assertEqual(len(left.get('conflict_receipts', [])), 1)
        self.assertEqual(right.get('conflict_receipts', []), [])
        result = self.resolver.resolve(**self.args, request_id='partial')
        self.assertEqual(left['conflict_receipts'][0]['event_id'], result['event_id'])
        self.assertEqual(self.authority._read(self.right)['_source']['conflict_group'],
                         result['conflict_group'])

    def test_partial_write_refuses_if_recorded_half_edited(self):
        original = self.authority._write
        writes = 0

        def write_then_lose_ack(*args, **kwargs):
            nonlocal writes
            result = original(*args, **kwargs)
            writes += 1
            if writes == 1:
                raise RuntimeError('synthetic lost acknowledgement')
            return result

        with patch.object(self.authority, '_write', side_effect=write_then_lose_ack):
            with self.assertRaisesRegex(RuntimeError, 'lost acknowledgement'):
                self.resolver.resolve(**self.args, request_id='partial-recorded')
        recorded = self.authority._read(self.left)
        edited = dict(recorded['_source'])
        edited['category'] = 'procedure'
        self.authority._write(self.left, edited, recorded)
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        with self.assertRaisesRegex(RuntimeError, 'advanced after partial'):
            self.resolver.resolve(**self.args, request_id='partial-recorded')
        self.assertEqual([self.authority._read(ident) for ident in (self.left, self.right)], before)

    def test_partial_write_refuses_after_peer_has_newer_decision(self):
        original = self.authority._write
        writes = 0

        def write_then_lose_ack(*args, **kwargs):
            nonlocal writes
            result = original(*args, **kwargs)
            writes += 1
            if writes == 1:
                raise RuntimeError('synthetic lost acknowledgement')
            return result

        with patch.object(self.authority, '_write', side_effect=write_then_lose_ack):
            with self.assertRaisesRegex(RuntimeError, 'lost acknowledgement'):
                self.resolver.resolve(**self.args, request_id='partial')
        self.resolver.resolve(**{**self.args, 'winner': self.right}, request_id='newer')
        before = [self.authority._read(ident) for ident in (self.left, self.right)]
        with self.assertRaisesRegex(RuntimeError, 'advanced after partial'):
            self.resolver.resolve(**self.args, request_id='partial')
        self.assertEqual([self.authority._read(ident) for ident in (self.left, self.right)], before)
