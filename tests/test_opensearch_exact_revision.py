"""Synthetic contract for exact audit selection, independent of temporal recall."""
import unittest
from unittest.mock import patch

from palimpsest import opensearch_revision
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ExactRevisionTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        self.authority.initialize()
        self.instant = '2026-02-01T00:00:00Z'
        self.ident = self.authority.remember('Orchid original', 'fixture:original',
                                            t_valid='2026-01-01T00:00:00Z')['id']
        self.authority.correct(self.ident, 'Orchid updated', 'fixture:second', 1, t_valid=self.instant)
        self.authority.correct(self.ident, 'Orchid updated', 'fixture:third', 2, t_valid=self.instant)

    def select(self, revision):
        return opensearch_revision.select_retained_revision(self.authority, self.ident, revision)

    def test_same_instant_revision_is_audit_only_and_body_free(self):
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        closed, tip = self.select(2), self.select(3)
        self.assertEqual(set(closed), {'id', 'revision', 'status', 'category', 'source',
                                      'updated_at', 't_valid', 't_invalid', 'content_sha256'})
        self.assertEqual((closed['id'], closed['revision'], closed['status'], closed['source']),
                         (self.ident, 2, 'superseded', 'fixture:second'))
        self.assertEqual((tip['revision'], tip['status'], tip['t_invalid']), (3, 'active', None))
        self.assertEqual(closed['t_valid'], closed['t_invalid'])
        self.assertEqual(closed['t_invalid'], tip['t_valid'])
        self.assertEqual(closed['content_sha256'], tip['content_sha256'])
        self.assertEqual([row['revision'] for row in self.authority.search('Orchid', as_of=self.instant)], [3])

    def test_requires_positive_integer_and_actual_retained_snapshot(self):
        for revision in (True, 0, -1, '2', 2.0):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, 'positive integer'):
                self.select(revision)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.select(4)
        row = self.backend.documents[self.ident]['_source']
        row.pop('correction_events')
        row['temporal_history'] = []
        self.assertIsNone(self.select(2)['t_invalid'])
        row['history'].pop()
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.select(2)

    def test_scope_and_retention_gate_historical_selection(self):
        row = self.backend.documents[self.ident]['_source']
        row['workspace'] = 'other'
        with self.assertRaisesRegex(RuntimeError, 'authority readback'):
            self.select(2)
        row['workspace'] = 'history'
        row['expires_at'] = '2000-01-01T00:00:00Z'
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.select(2)
        del row['expires_at']
        self.authority.forget(self.ident, 3)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            self.select(2)

    def test_exact_selection_withholds_snapshot_when_readback_cas_changes(self):
        original_request = self.backend._request
        reads = 0

        def request(method, path, *args, **kwargs):
            nonlocal reads
            if method == 'GET' and path.partition('?')[0] == '/_doc/' + self.ident:
                reads += 1
                if reads == 2:
                    self.backend.documents[self.ident]['_seq_no'] += 1
            return original_request(method, path, *args, **kwargs)

        with patch.object(self.backend, '_request', side_effect=request):
            with self.assertRaisesRegex(RuntimeError, 'revision changed during readback'):
                self.select(2)
        self.assertEqual(reads, 2)
        self.assertEqual(self.select(2)['revision'], 2)
