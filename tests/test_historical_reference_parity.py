"""Offline comparison of private historical reference reads, not access grants."""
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

    def test_sqlite_direct_receipt_also_rejects_digest_drift(self):
        with self.local._connection(write=True) as db:
            db.execute('UPDATE evidence_revision_attestations SET content_sha256=? WHERE evidence_id=?',
                       ('0' * 64, self.local_ref))
        for digest in (self.digest, '0' * 64):
            self.assertEqual(self.evidence._discover_revision_evidence(self.old['id'], content_sha256=digest), ())
        self.assertIsNone(self.evidence._read_evidence_attestation(self.local_ref, self.old['id']))
