"""Exact historical reference parity and SQLite's public temporal opt-in."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.improvements import MemoryImprovements
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_provenance import OpenSearchProvenanceService
from palimpsest.opensearch_revision import select_retained_revision
from palimpsest.research import ResearchLayer
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture
from tests.test_opensearch_retrieval_provenance import RetrievalEvidenceFixture


class HistoricalReferenceParity(unittest.TestCase):
    first = '2026-01-01T00:00:00Z'
    boundary = '2026-02-01T00:00:00Z'
    expiry = '2099-01-01T00:00:00Z'
    content = 'Synthetic copper orchid'
    evidence_body = 'Synthetic private evidence body'

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='synthetic', workspace='w')
        self.evidence = MemoryImprovements(self.local)
        self.native = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'w')
        self.native.initialize()
        self.provenance = OpenSearchProvenanceService(RetrievalEvidenceFixture(), 'synthetic', 'w')
        self.provenance.initialize()
        self.digest = hashlib.sha256(self.content.encode()).hexdigest()
        self.old = remember_verified(self.local, self.content, 'fixture', t_valid=self.first)
        self.native_old = self.native.remember(self.content, 'fixture', t_valid=self.first)
        attested = self.evidence._append_evidence(
            self.evidence_body, 'fixture', memory_ids=[self.old['id']], _attest_revisions=True)
        assert attested is not None
        self.local_ref = attested['id']
        self.provenance.append('old-ref', content=self.evidence_body, source='fixture',
                               source_id=self.native_old['id'], request_id='old-ref',
                               provenance={'source_version': '1', 'source_hash': self.digest})
        self.new = self.local.correct(self.old['id'], self.content, 'corrected', t_valid=self.boundary)
        self.native_new = self.native.correct(self.native_old['id'], self.content, 'corrected', 1,
                                              t_valid=self.boundary)

    def refs(self, local, native, as_of, digest):
        return (self.evidence._discover_revision_evidence(local['id'], content_sha256=digest),
                self.provenance._recall_temporal_graph(self.native, [native], as_of=as_of))

    def test_public_flag_exposes_matching_reference_ids_without_bodies(self):
        from palimpsest.service import Service

        service = Service(self.local)
        arguments = {'query': 'Synthetic copper orchid', 'as_of': self.first,
                     'include_evidence_references': True}
        response = service.dispatch('search_hybrid', arguments)
        self.assertEqual([row['id'] for row in response['results']], [self.old['id']])
        references = response['temporal_evidence_references']
        self.assertEqual(references['version'], 'sqlite-temporal-evidence-references-v1')
        self.assertEqual(references['policy'], 'already-recalled-revision-v1')
        self.assertIs(references['bodies'], False)
        self.assertFalse(references['truncated'])
        self.assertEqual([(edge['evidence']['id'], edge['evidence']['relation'])
                          for edge in references['edges']], [(self.local_ref, 'supports')])
        self.assertEqual({edge['record']['id'] for edge in references['edges']}, {self.old['id']})
        self.assertEqual({edge['record']['content_sha256'] for edge in references['edges']},
                         {self.digest})
        for private in (self.evidence_body, 'provenance_json', 'fixture'):
            self.assertNotIn(private, repr(references))

        interval = {'query': arguments['query'], 'overlap_start': self.first,
                    'overlap_end': self.boundary, 'include_evidence_references': True}
        self.assertEqual(service.dispatch('search_hybrid', interval)['temporal_evidence_references'], references)
        successor = service.dispatch('search_hybrid', {**arguments, 'as_of': self.boundary})
        self.assertEqual([row['id'] for row in successor['results']], [self.new['id']])
        self.assertEqual(successor['temporal_evidence_references']['edges'], [])

        self.assertNotIn('temporal_evidence_references', service.dispatch(
            'search_hybrid', {'query': 'Synthetic copper orchid', 'as_of': self.first}))
        for refused in ({'include_evidence_references': True},
                        {'include_evidence_references': True, 'as_of': self.first,
                         'typo_policy': {'version': 'typo-fallback-v1', 'terms': ['orchid']}}):
            with self.subTest(refused=refused), self.assertRaises(ValueError):
                service.dispatch('search_hybrid', {'query': 'Synthetic copper orchid', **refused})

        ResearchLayer(self.local).set_retention(self.old['id'], self.expiry)
        with patch.object(self.local, '_now', return_value='2098-12-31T23:59:59Z'):
            for requested in (arguments, interval):
                self.assertEqual(service.dispatch('search_hybrid', requested)['temporal_evidence_references'],
                                 references)
        with patch.object(self.local, '_now', return_value=self.expiry):
            for requested in (arguments, interval):
                expired = service.dispatch('search_hybrid', requested)
                ordinary = {key: value for key, value in requested.items() if key != 'include_evidence_references'}
                self.assertEqual(expired['results'], service.dispatch('search_hybrid', ordinary)['results'])
                self.assertEqual(expired['temporal_evidence_references']['edges'], [])
                self.assertNotIn(self.evidence_body, repr(expired))

    def test_same_digest_is_not_a_substitute_for_revision_identity(self):
        for row, version, source in ((self.native_old, 1, 'fixture'), (self.native_new, 2, 'corrected')):
            with self.subTest(version=version):
                metadata = select_retained_revision(self.native, row['id'], version)
                self.assertEqual((metadata['revision'], metadata['source'], metadata['content_sha256']),
                                 (version, source, self.digest))
                self.assertNotIn('content', metadata)
        local, graph = self.refs(self.old, self.native_old, self.first, self.digest)
        self.assertEqual(local, ((self.local_ref, 'supports'),))
        self.assertFalse(graph['truncated'])
        self.assertEqual(graph['edges'], [{'relation': 'evidence_for',
            'record': {'id': self.native_old['id'], 'revision': 1, 'content_sha256': self.digest},
            'evidence': {'id': 'old-ref', 'revision': 1, 'stale_status': 'current', 'review_status': 'unreviewed'}}])
        self.assertNotIn(self.evidence_body, repr((local, graph)))
        self.assertEqual(self.evidence._read_evidence_attestation(self.local_ref, self.old['id']), self.digest)
        local, graph = self.refs(self.new, self.native_new, self.boundary, self.digest)
        self.assertEqual((local, graph['edges']), ((), []))

    def test_current_retention_overrides_historical_reference_at_exact_cutoff(self):
        ResearchLayer(self.local).set_retention(self.old['id'], self.expiry)
        self.native.set_retention(self.native_old['id'], self.expiry, expected_revision=2)
        for now, count in (('2098-12-31T23:59:59Z', 1), (self.expiry, 0)):
            with (self.subTest(now=now), patch.object(self.local, '_now', return_value=now),
                  patch('palimpsest.opensearch_authority._now', return_value=now)):
                local, graph = self.refs(self.old, self.native_old, self.first, self.digest)
                self.assertEqual((len(local), len(graph['edges'])), (count, count))
                self.assertFalse(graph['truncated'])

    def test_tip_retention_is_revision_scoped_like_sqlite(self):
        # SQLite suppression is keyed to the selected fact ID: the corrected
        # tip disappears while its predecessor remains recallable. Native
        # revision retention must match that boundary, not expire the record.
        ResearchLayer(self.local).set_retention(self.new['id'], self.expiry, policy='suppress')
        self.native.set_revision_retention(self.native_new['id'], 2, self.expiry,
                                           'suppress', expected_revision=2)
        preview = self.native.revision_retention_preview(self.expiry)
        self.assertEqual(preview['items'], [{'id': self.native_new['id'], 'revision': 2,
                                             'expires_at': self.expiry, 'policy': 'suppress'}])
        self.native.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'parity-tip-retention')
        for now in ('2098-12-31T23:59:59Z', self.expiry):
            with (self.subTest(now=now), patch.object(self.local, '_now', return_value=now),
                  patch('palimpsest.opensearch_authority._now', return_value=now)):
                local, graph = self.refs(self.old, self.native_old, self.first, self.digest)
                self.assertEqual(local, ((self.local_ref, 'supports'),))
                self.assertEqual(len(graph['edges']), 1)
                self.assertFalse(graph['truncated'])
                local_results = (self.local.search_hybrid(self.content, as_of=self.first),
                                 self.local.search_hybrid(self.content, overlap_start=self.first,
                                                          overlap_end=self.boundary))
                native_results = (self.native.search(self.content, as_of=self.first),
                                  self.native.search(self.content, overlap_start=self.first,
                                                     overlap_end=self.boundary))
                for local_rows, native_rows in zip(local_results, native_results, strict=True):
                    self.assertEqual([row['id'] for row in local_rows], [self.old['id']])
                    self.assertEqual([(row['id'], row['revision']) for row in native_rows],
                                     [(self.native_old['id'], 1)])

    def test_sqlite_direct_receipt_also_rejects_digest_drift(self):
        with self.local._connection(write=True) as db:
            db.execute('UPDATE evidence_revision_attestations SET content_sha256=? WHERE evidence_id=?',
                       ('0' * 64, self.local_ref))
        for digest in (self.digest, '0' * 64):
            self.assertEqual(self.evidence._discover_revision_evidence(self.old['id'], content_sha256=digest), ())
        self.assertIsNone(self.evidence._read_evidence_attestation(self.local_ref, self.old['id']))
