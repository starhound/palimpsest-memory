import unittest
from unittest.mock import patch

from adapters.opensearch_revision_mcp import correction_history
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class DurableCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'revision')
        self.store.initialize()
        self.ident = self.store.remember('Orchid copper', 'fixture:initial', t_valid='2026-01-01T00:00:00Z')['id']

    def test_atomic_lineage_and_exact_replay_survive_retention_edit(self):
        args = (self.ident, 'Orchid silver', 'fixture:corrected', 1)
        kwargs = {'t_valid': '2026-02-01T00:00:00Z', 'actor': 'writer-a', 'request_id': 'request-a'}
        with patch('palimpsest.opensearch_authority._now', return_value='2026-02-02T00:00:00Z'):
            result = self.store.correct(*args, **kwargs)
        first = correction_history(self.store, self.ident)['events'][0]
        self.assertEqual((first['actor'], first['request_id'], first['created_at']),
                         ('writer-a', 'request-a', '2026-02-02T00:00:00Z'))
        self.assertEqual(self.store.correct(*args, **kwargs), result)
        for changed in ({'actor': 'writer-b'}, {'t_valid': '2026-02-03T00:00:00Z'}):
            with self.assertRaises((ValueError, WriteConflict)):
                self.store.correct(*args, **{**kwargs, **changed})
        self.store.set_retention(self.ident, '2099-01-01T00:00:00Z', expected_revision=2)
        self.assertEqual(correction_history(self.store, self.ident)['events'][0], first)
        with self.assertRaises((ValueError, WriteConflict)):
            self.store.correct(*args, **kwargs)
        self.store.forget(self.ident, 3)
        self.assertNotIn('correction_events', self.backend.documents[self.ident]['_source'])
        with self.assertRaises(ValueError):
            correction_history(self.store, self.ident)

    def test_legacy_history_never_fabricates_events(self):
        self.store.correct(self.ident, 'Orchid silver', 'fixture:corrected', 1)
        row = self.backend.documents[self.ident]['_source']
        row.pop('correction_events')
        with self.assertRaisesRegex(RuntimeError, 'legacy'):
            correction_history(self.store, self.ident)

    def test_corrupt_event_is_rejected(self):
        self.store.correct(self.ident, 'Orchid silver', 'fixture:corrected', 1, actor='writer', request_id='id')
        row = self.backend.documents[self.ident]['_source']
        row['correction_events'][0]['actor'] = 42
        with self.assertRaises(RuntimeError):
            correction_history(self.store, self.ident)

    def test_event_hashes_are_committed_and_bind_snapshots(self):
        self.store.correct(self.ident, 'Orchid silver', 'fixture:corrected', 1)
        row = self.backend.documents[self.ident]['_source']
        event = row['correction_events'][0]
        self.assertEqual(event['old_content_sha256'], correction_history(self.store, self.ident)['events'][0]['old_content_sha256'])
        row['history'][0]['content'] = 'Orchid tampered'
        with self.assertRaises(RuntimeError):
            correction_history(self.store, self.ident)
