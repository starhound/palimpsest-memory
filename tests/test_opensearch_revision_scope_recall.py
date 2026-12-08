"""Revision-scoped retention must gate every returned revision independently.

The SQLite authority keys retention to one fact identity. A correction creates
a separate fact, so suppressing a corrected tip leaves its predecessor
searchable. The native authority stores a correction chain as revisions of one
record; the temptation is to check one record-wide deadline and hide the whole
chain. These tests require the native read paths to check the exact revision
that is about to be returned, while keeping the top-level record deadline.
"""
import copy
import hashlib
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from palimpsest.opensearch_revision import (
    correction_history,
    inspect_retained,
    select_correction_edge,
    select_retained_revision,
)
from palimpsest.temporal import instant_value
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_retrieval_provenance import RetrievalEvidenceFixture
from tests.test_opensearch_revision_retention import (
    _AFTER,
    _DEADLINE,
    DOC,
    REVISION_TWO,
    FilteredFixture,
)

_START = '2026-01-01T00:00:00Z'
_CORRECTION = '2026-02-01T00:00:00Z'
_DIGEST = hashlib.sha256(DOC.encode()).hexdigest()
_TIP_DIGEST = hashlib.sha256(REVISION_TWO.encode()).hexdigest()


class RevisionScopeRecallTests(unittest.TestCase):
    def setUp(self):
        self.backend = FilteredFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'revision-scope', 'workspace')
        self.store.initialize()
        self.ident = self.store.remember(DOC, 'fixture', request_id='scope-create',
                                         t_valid=_START)['id']
        self.store.correct(self.ident, REVISION_TWO, 'fixture', 1, t_valid=_CORRECTION,
                           request_id='scope-correct')

    def _apply(self, revision, policy, deadline=_DEADLINE, request='scope-retain'):
        self.store.set_revision_retention(self.ident, revision, deadline, policy,
                                          expected_revision=2)
        preview = self.store.revision_retention_preview(_AFTER)
        return self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True, request)

    def test_suppressed_tip_leaves_predecessor_point_and_interval_recallable(self):
        self._apply(2, 'suppress')
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid'), [])
            point = self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
            interval = self.store.search('Copper Orchid',
                                         overlap_start=_START, overlap_end=_CORRECTION)
        self.assertEqual([(row['id'], row['revision'], row['content']) for row in point],
                         [(self.ident, 1, DOC)])
        self.assertEqual([(row['revision'], row['content']) for row in interval],
                         [(1, DOC)])

    def test_suppressed_predecessor_does_not_hide_the_unsuppressed_tip(self):
        self._apply(1, 'suppress')
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            current = self.store.search('Silver Orchid')
            early = self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
            late = self.store.search('Silver Orchid', as_of='2026-02-15T00:00:00Z')
        self.assertEqual([(row['revision'], row['content']) for row in current],
                         [(2, REVISION_TWO)])
        self.assertEqual(early, [])
        self.assertEqual([(row['revision'], row['content']) for row in late],
                         [(2, REVISION_TWO)])

    def test_historical_lexical_suppression_is_per_revision(self):
        backend = FilteredFixture()
        store = OpenSearchAuthority(backend, Embeddings(), 'revision-scope', 'workspace',
                                    historical_lexical=True)
        store.initialize()
        ident = store.remember(DOC, 'fixture', request_id='lexical-create',
                              t_valid=_START)['id']
        store.correct(ident, REVISION_TWO, 'fixture', 1, t_valid=_CORRECTION,
                      request_id='lexical-correct')
        # The historical-lexical layout stores predecessor bodies in the nested
        # index, which is exactly where over-suppression hides evidence.
        store.set_revision_retention(ident, 2, _DEADLINE, 'suppress', expected_revision=2)
        preview = store.revision_retention_preview(_AFTER)
        store.revision_retention_execute(preview['now'], preview['policy_version'],
                                         preview['preview_hash'], True, 'lexical-retain')
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            rows = store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
        self.assertEqual([(row['revision'], row['content']) for row in rows], [(1, DOC)])

    def test_record_wide_deadline_still_hides_every_revision(self):
        # Revision scoping must not relax the existing whole-record contract.
        self.store.set_retention(self.ident, _DEADLINE, expected_revision=2)
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid'), [])
            self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])

    def test_suppressed_revision_evidence_withholds_content_but_keeps_chain_verifiable(self):
        self._apply(1, 'suppress')
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            select_retained_revision(self.store, self.ident, 1)
        self.assertEqual(select_retained_revision(self.store, self.ident, 2)['content_sha256'],
                         _TIP_DIGEST)
        history = correction_history(self.store, self.ident)
        self.assertEqual(history['event_count'], 1)
        self.assertEqual(history['events'][0]['field_diff']['status'], 'unavailable')
        self.assertNotIn(DOC, repr(history))
        self.assertEqual(self.store.inspect(self.ident)['history'], [])
        event_id = self.backend.documents[self.ident]['_source']['correction_events'][0]['event_id']
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            select_correction_edge(self.store, self.ident, event_id)

    def test_suppressed_tip_leaves_predecessor_evidence_readable(self):
        self._apply(2, 'suppress')
        selected = select_retained_revision(self.store, self.ident, 1)
        self.assertEqual((selected['revision'], selected['content_sha256']), (1, _DIGEST))
        history = correction_history(self.store, self.ident)
        self.assertEqual(history['event_count'], 1)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            select_retained_revision(self.store, self.ident, 2)
        with self.assertRaisesRegex(ValueError, 'memory not available'):
            inspect_retained(self.store, self.ident)

    def test_deleted_tip_keeps_predecessor_evidence_readable(self):
        self._apply(2, 'delete')
        selected = select_retained_revision(self.store, self.ident, 1)
        self.assertEqual((selected['revision'], selected['content_sha256']), (1, _DIGEST))
        self.assertNotIn('content', selected)
        # The tombstoned tip is auditable as a hash, never as content.
        tip = select_retained_revision(self.store, self.ident, 2)
        self.assertEqual(tip['content_sha256'], _TIP_DIGEST)
        self.assertNotIn('content', tip)
        self.assertEqual(correction_history(self.store, self.ident)['event_count'], 1)
        provenance = OpenSearchProvenanceService(RetrievalEvidenceFixture(),
                                                 'revision-scope', 'workspace')
        provenance.initialize()
        self.assertEqual(provenance._eligible_temporal_bindings(
            self.store, self.ident, {'1': _DIGEST}, point=instant_value('2026-01-15T00:00:00Z'),
            start=None, end=None), {'1'})

    def test_provenance_temporal_readback_uses_each_revision_policy(self):
        provenance = OpenSearchProvenanceService(RetrievalEvidenceFixture(),
                                                 'revision-scope', 'workspace')
        provenance.initialize()
        bindings = {'1': _DIGEST}
        self._apply(2, 'suppress')
        self.assertEqual(provenance._eligible_temporal_bindings(
            self.store, self.ident, bindings, point=instant_value('2026-01-15T00:00:00Z'),
            start=None, end=None), {'1'})
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(provenance._eligible_temporal_bindings(
                self.store, self.ident, bindings, point=instant_value('2026-02-15T00:00:00Z'),
                start=None, end=None), set())

    def test_unknown_revision_policy_state_fails_closed(self):
        self._apply(1, 'suppress')
        saved = copy.deepcopy(self.backend.documents[self.ident]['_source'])
        self.backend.documents[self.ident]['_source']['revision_retention'][0]['status'] = 'unknown'
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid'), [])
            self.assertEqual(self.store.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])
        with self.assertRaisesRegex(RuntimeError, 'readback'):
            select_retained_revision(self.store, self.ident, 2)
        self.backend.documents[self.ident]['_source'] = saved


class RevisionRetentionReleaseTests(unittest.TestCase):
    def setUp(self):
        self.backend = FilteredFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'revision-scope', 'workspace')
        self.store.initialize()
        self.ident = self.store.remember(DOC, 'fixture', request_id='release-create',
                                         t_valid=_START)['id']
        self.store.correct(self.ident, REVISION_TWO, 'fixture', 1, t_valid=_CORRECTION,
                           request_id='release-correct')

    def _apply(self, revision, policy, deadline=None, request='release-retain'):
        deadline = deadline or _DEADLINE
        self.store.set_revision_retention(self.ident, revision, deadline, policy,
                                          expected_revision=2)
        preview = self.store.revision_retention_preview(_AFTER)
        self.store.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True, request)

    def test_release_pending_policy_is_cas_safe_and_keeps_other_deadlines(self):
        self.store.set_revision_retention(self.ident, 1, _DEADLINE, 'suppress', expected_revision=2)
        self.store.set_revision_retention(self.ident, 2, '2026-03-05T00:00:00Z', 'delete',
                                          expected_revision=2)
        before = copy.deepcopy(self.backend.documents[self.ident]['_source']['revision_retention'])
        released = self.store.release_revision_retention(
            self.ident, 1, expected_revision=2)
        self.assertEqual((released['revision'], released['policy']), (1, 'suppress'))
        stored = self.backend.documents[self.ident]['_source']
        self.assertEqual([(item['revision'], item['expires_at'], item['policy'])
                          for item in stored['revision_retention']],
                         [(2, '2026-03-05T00:00:00Z', 'delete')])
        self.assertEqual(stored['revision_expiry'], ['2026-03-05T00:00:00Z'])
        self.assertEqual(before[1]['content_sha256'],
                         stored['revision_retention'][0]['content_sha256'])
        with self.assertRaisesRegex(Exception, 'revision changed'):
            self.store.release_revision_retention(self.ident, 1, expected_revision=1)
        self.assertEqual(self.backend.documents[self.ident]['_source'], stored)

    def test_release_suppressed_policy_restores_only_that_revision(self):
        self._apply(2, 'suppress')
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual(self.store.search('Silver Orchid'), [])
        released = self.store.release_revision_retention(self.ident, 2, expected_revision=2)
        self.assertEqual(released['revision_status'], 'released')
        with patch('palimpsest.opensearch_authority._now', return_value=_AFTER):
            self.assertEqual([row['revision'] for row in self.store.search('Silver Orchid')], [2])
            self.assertEqual([row['revision'] for row in self.store.search(
                'Copper Orchid', as_of='2026-01-15T00:00:00Z')], [1])

    def test_release_refuses_physical_deletion_and_never_revives_a_tombstone(self):
        self._apply(1, 'delete', request='release-delete-predecessor')
        with self.assertRaisesRegex(ValueError, 'physical|deleted'):
            self.store.release_revision_retention(self.ident, 1, expected_revision=2)
        self.store.set_revision_retention(self.ident, 2, _DEADLINE, 'delete', expected_revision=2)
        preview = self.store.revision_retention_preview(_AFTER)
        self.store.revision_retention_execute(preview['now'], preview['policy_version'],
                                              preview['preview_hash'], True, 'release-delete-tip')
        self.assertEqual(self.backend.documents[self.ident]['_source']['state'], 'revision_deleted')
        with self.assertRaisesRegex(ValueError, 'physical|deleted|tombstone'):
            self.store.release_revision_retention(self.ident, 2, expected_revision=2)
        with self.assertRaisesRegex(ValueError, 'memory not available|physical|deleted'):
            self.store.set_revision_retention(self.ident, 1, _DEADLINE, 'suppress',
                                              expected_revision=2)

    def test_release_rejects_an_unknown_policy_version(self):
        self.store.set_revision_retention(self.ident, 1, _DEADLINE, 'suppress', expected_revision=2)
        with self.assertRaisesRegex(ValueError, 'policy version'):
            self.store.release_revision_retention(
                self.ident, 1, expected_revision=2, policy_version='revision-unknown-v9')


class RevisionRetentionSchemaGenerationTests(unittest.TestCase):
    def setUp(self):
        self.backend = FilteredFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'revision-scope', 'workspace')
        self.store.initialize()

    def test_new_mapping_declares_a_versioned_revision_retention_generation(self):
        meta = self.backend.mapping['_meta']
        self.assertEqual(meta['schema'], 'palimpsest-authority-v1')
        self.assertEqual(meta['revision_retention'], 'palimpsest-authority-revision-retention-v1')
        self.assertEqual(self.store.revision_retention_generation,
                         'palimpsest-authority-revision-retention-v1')

    def test_legacy_generation_reads_but_refuses_revision_retention_until_upgraded(self):
        ident = self.store.remember(DOC, 'fixture', request_id='generation-legacy')['id']
        # Simulate an index created before the retention generation existed.
        self.backend.mapping['_meta'].pop('revision_retention')
        legacy = OpenSearchAuthority(self.backend, Embeddings(), 'revision-scope', 'workspace')
        self.assertEqual(legacy.inspect(ident)['content'], DOC)
        self.assertEqual(legacy.revision_retention_generation, 'legacy')
        with self.assertRaisesRegex(ValueError, 'generation'):
            legacy.set_revision_retention(ident, 1, _DEADLINE, 'suppress', expected_revision=1)
        legacy.initialize()
        self.assertEqual(self.backend.mapping['_meta']['revision_retention'],
                         'palimpsest-authority-revision-retention-v1')
        legacy.set_revision_retention(ident, 1, _DEADLINE, 'suppress', expected_revision=1)
        self.assertEqual(self.backend.documents[ident]['_source']['revision_expiry'], [_DEADLINE])


if __name__ == '__main__':
    unittest.main()
