"""Synthetic contract for exact audit selection, independent of temporal recall."""
import unittest
from copy import deepcopy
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


class CorrectionEdgeTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        self.authority.initialize()
        self.instant = '2026-02-01T00:00:00Z'
        self.ident = self.authority.remember('Orchid', 'fixture:original',
                                            t_valid='2026-01-01T00:00:00Z')['id']
        for revision, source in ((1, 'fixture:second'), (2, 'fixture:third')):
            self.authority.correct(self.ident, 'Orchid', source, revision, t_valid=self.instant,
                                   actor='fixture:actor', request_id=f'fixture:request-{revision}')
        self.row = self.backend.documents[self.ident]['_source']
        self.event_ids = [event['event_id'] for event in
                          opensearch_revision.correction_history(self.authority, self.ident)['events']]

    def select(self, event_id):
        return opensearch_revision.select_correction_edge(self.authority, self.ident, event_id)

    def test_committed_events_bind_exact_same_instant_same_digest_selectors(self):
        reopened = OpenSearchAuthority(self.backend, Embeddings(), 'contract', 'history')
        self.assertNotEqual(*self.event_ids)
        for revision, event_id in reversed(list(enumerate(self.event_ids, 1))):
            with self.subTest(revision=revision):
                with (patch.object(opensearch_revision, 'field_diff', side_effect=AssertionError('diff')),
                      patch.object(reopened.embedder, 'embed', side_effect=AssertionError('embedding')),
                      patch.object(self.backend, '_request', wraps=self.backend._request) as requests):
                    edge = opensearch_revision.select_correction_edge(reopened, self.ident, event_id)
                self.assertEqual(edge, {
                    'contract_version': 'correction-edge-v1', 'event_id': event_id,
                    'before': {'id': self.ident, 'revision': revision},
                    'after': {'id': self.ident, 'revision': revision + 1},
                })
                path = '/_doc/' + self.ident
                self.assertEqual([call.args[:2] for call in requests.call_args_list],
                                 [('GET', route) for route in ('', '/', path, path, '', '/')])
                before, after = [opensearch_revision.select_retained_revision(
                    reopened, edge[side]['id'], edge[side]['revision']) for side in ('before', 'after')]
                self.assertEqual(before['content_sha256'], after['content_sha256'])
                self.assertEqual(before['t_invalid'], self.instant)
                self.assertEqual(after['t_valid'], self.instant)
                sources = ('fixture:original', 'fixture:second', 'fixture:third')
                self.assertEqual((before['source'], after['source']), sources[revision - 1:revision + 1])
                if revision == 2:
                    self.assertEqual(before['t_valid'], after['t_valid'])

    def test_missing_foreign_and_legacy_events_are_unavailable(self):
        other = self.authority.remember('Orchid elsewhere', 'fixture:other',
                                        t_valid='2026-01-01T00:00:00Z')['id']
        self.authority.correct(other, 'Orchid elsewhere', 'fixture:other-corrected', 1, t_valid=self.instant)
        foreign = self.backend.documents[other]['_source']['correction_events'][0]['event_id']
        for event_id in ('0' * 32, foreign):
            with self.subTest(event_id=event_id), self.assertRaisesRegex(ValueError, '^memory not available$'):
                self.select(event_id)
        self.row.pop('correction_events')
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.select(self.event_ids[0])

    def test_selectors_are_canonical_and_record_scope_is_checked(self):
        for ident, event_id in ((self.ident + '/', self.event_ids[0]), (self.ident, 'A' * 32),
                                (self.ident, self.event_ids[0] + '\n'), (self.ident, None)):
            with self.subTest(ident=ident, event_id=event_id):
                with patch.object(self.backend, '_request', wraps=self.backend._request) as requests:
                    with self.assertRaisesRegex(ValueError, '^invalid (memory|event) id$'):
                        opensearch_revision.select_correction_edge(self.authority, ident, event_id)
                self.assertFalse(any(call.args[1].startswith('/_doc/') for call in requests.call_args_list))
        self.row['workspace'] = 'other'
        with self.assertRaisesRegex(RuntimeError, '^invalid OpenSearch authority readback$'):
            self.select(self.event_ids[0])

    def test_duplicate_event_id_is_rejected_even_with_distinct_endpoints(self):
        self.row['correction_events'][1]['event_id'] = self.event_ids[0]
        with self.assertRaisesRegex(RuntimeError, '^ambiguous OpenSearch correction event$'):
            self.select(self.event_ids[0])

    def test_inconsistent_or_incomplete_endpoint_binding_is_rejected(self):
        original = deepcopy(self.row)
        cases = (
            ('source', 'invalid OpenSearch authority readback',
             lambda: self.row['correction_events'][1].update(source_ref='fixture:tampered')),
            ('digest', 'invalid OpenSearch authority readback',
             lambda: self.row['correction_events'][1].update(new_content_sha256='0' * 64)),
            ('boundary', 'inconsistent OpenSearch correction boundary',
             lambda: self.row.update(valid_from='2026-03-01T00:00:00Z')),
            ('effective time', 'inconsistent OpenSearch correction event',
             lambda: self.row['correction_events'][1].update(effective_at='2026-03-01T00:00:00Z')),
            ('missing boundary', 'incomplete OpenSearch correction boundary',
             lambda: self.row['temporal_history'].pop()),
        )
        for name, message, corrupt in cases:
            with self.subTest(name=name):
                self.row.update(deepcopy(original))
                corrupt()
                with self.assertRaisesRegex(RuntimeError, f'^{message}$'):
                    self.select(self.event_ids[1])

    def test_retention_edit_does_not_substitute_the_tip_for_a_missing_endpoint(self):
        expected = self.select(self.event_ids[0])
        before = self.select(self.event_ids[1])
        self.assertEqual(before['after']['revision'], 3)
        self.authority.set_retention(self.ident, '2099-01-01T00:00:00Z', expected_revision=3)
        self.assertEqual(self.select(self.event_ids[0]), expected)
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.select(self.event_ids[1])

    def test_expiry_at_cutoff_and_forget_revoke_both_endpoints(self):
        event_id = self.event_ids[1]
        self.row['expires_at'] = '2099-01-01T00:00:00Z'
        before_cutoff = '2098-12-31T23:59:59Z'
        clock = 'palimpsest.opensearch_authority._now'
        with patch(clock, return_value=before_cutoff):
            self.assertEqual(self.select(event_id)['after']['revision'], 3)
        for instants in ([self.row['expires_at']], [before_cutoff, before_cutoff, self.row['expires_at']]):
            with self.subTest(instants=instants), patch(clock, side_effect=instants):
                with self.assertRaisesRegex(ValueError, '^memory not available$'):
                    self.select(event_id)
        self.authority.forget(self.ident, 3)
        with self.assertRaisesRegex(ValueError, '^memory not available$'):
            self.select(event_id)

    def test_partial_readback_and_cas_drift_withhold_the_entire_edge(self):
        original_request = self.backend._request
        for changes, message in (({'_shards': {'failed': 1}}, 'incomplete OpenSearch revision readback'),
                                 ({'_seq_no': 999}, 'OpenSearch revision changed during readback'),
                                 ({'_primary_term': 2}, 'OpenSearch revision changed during readback')):
            reads = 0

            def request(method, path, *args, fixture_changes=changes, **kwargs):
                nonlocal reads
                response = original_request(method, path, *args, **kwargs)
                if method == 'GET' and path == '/_doc/' + self.ident:
                    reads += 1
                    if reads == 2:
                        return {**response, **fixture_changes}
                return response

            with self.subTest(changes=changes), patch.object(self.backend, '_request', side_effect=request):
                with self.assertRaisesRegex(RuntimeError, f'^{message}$'):
                    self.select(self.event_ids[1])
                self.assertEqual(reads, 2)
