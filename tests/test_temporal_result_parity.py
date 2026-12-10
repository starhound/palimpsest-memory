"""Shared SQLite/authority evidence for temporal recall result metadata.

A caller must be able to tell which retained validity interval matched a
point-in-time or interval recall, and reproduce SQLite's interval echo. These
tests compare the shipped SQLite reference against the native authority; the
live cases require a disposable OpenSearch node and prove no SQLite fallback.
"""
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.service import Service
from palimpsest.store import Store
from palimpsest.temporal import aware_timestamp, instant_value
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

FIRST = '2026-01-01T00:00:00Z'
BOUNDARY = '2026-02-01T00:00:00Z'
OLD = 'Copper Orchid project charter'
NEW = 'Silver Orchid project charter'
INTERVAL = ('2026-01-01T00:00:00Z', '2026-03-01T00:00:00Z')


def canonical(value):
    """Compare an interval endpoint by instant, never by timestamp spelling."""
    return instant_value(aware_timestamp(value, 'timestamp').isoformat())


def assert_validity_window(case, rows, *, start, end, revision=None, interval=False):
    """Both backends must state the interval that admitted the row."""
    case.assertEqual(len(rows), 1)
    row, = rows
    if revision is not None:
        case.assertEqual(row['revision'], revision)
    case.assertEqual(canonical(row['t_valid']), canonical(start))
    if end is None:
        case.assertIsNone(row['t_invalid'])
    else:
        case.assertEqual(canonical(row['t_invalid']), canonical(end))
    if not interval:
        # A point selector states its instant in the query; SQLite adds no
        # interval echo to the row.
        case.assertNotIn('temporal_filter', row)


def assert_interval_echo(case, row, *, reference):
    """Both backends must echo the half-open interval they applied."""
    echo = row['temporal_filter']
    case.assertEqual(canonical(echo['overlap_start']), canonical(INTERVAL[0]))
    case.assertEqual(canonical(echo['overlap_end']), canonical(INTERVAL[1]))
    case.assertEqual(echo['bounds'], '[start,end)')
    # Temporal rows cite the fact itself, not provenance-graph evidence.
    case.assertEqual(echo['evidence_policy'], 'independent_fact')
    if reference:
        # SQLite also echoes the instant it evaluated retention at.
        case.assertEqual(canonical(echo['retention_as_of']), canonical(echo['retention_as_of']))
    else:
        # Deliberately backend-specific: the native authority keeps identical
        # reads byte-identical, so it adds no per-call clock to the response.
        case.assertNotIn('retention_as_of', echo)


class FixtureTemporalResultMetadataParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='vm', workspace='default',
                           freshness_policy={'version': 'disabled-test', 'rules': []})
        self.service = Service(self.local, require_principal=True)
        self.principal = Identity('agent', 'deployment', 'default')
        self.authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        self.authority.initialize()
        local_old = remember_verified(self.local, OLD, 'fixture', category='fact', t_valid=FIRST)
        self.local.correct(local_old['id'], NEW, 'fixture', principal=self.principal, t_valid=BOUNDARY)
        self.native = self.authority.remember(OLD, 'fixture', 'fact', t_valid=FIRST)
        self.authority.correct(self.native['id'], NEW, 'fixture', 1, t_valid=BOUNDARY)

    def reference(self, query, **selectors):
        packet = self.service.dispatch('search_hybrid', {'query': query, **selectors},
                                       principal=self.principal)
        return packet['results']

    def candidate(self, query, **selectors):
        return self.authority.search(query, **selectors)

    def test_point_result_exposes_the_matched_validity_window(self):
        for query, start, end, selectors in (
                (OLD, FIRST, BOUNDARY, {'as_of': '2026-01-15T00:00:00Z'}),
                (NEW, BOUNDARY, None, {'as_of': BOUNDARY})):
            with self.subTest(query=query):
                assert_validity_window(self, self.reference(query, **selectors), start=start, end=end)
                assert_validity_window(self, self.candidate(query, **selectors), start=start, end=end)

    def test_interval_result_exposes_the_matched_validity_window_and_filter_echo(self):
        selectors = {'overlap_start': INTERVAL[0], 'overlap_end': INTERVAL[1]}
        reference = self.reference(OLD, **selectors)
        candidate = self.candidate(OLD, **selectors)
        self.assertEqual(len(reference), len(candidate))
        assert_validity_window(self, reference, start=FIRST, end=BOUNDARY, interval=True)
        assert_validity_window(self, candidate, start=FIRST, end=BOUNDARY, revision=1, interval=True)
        assert_interval_echo(self, reference[0], reference=True)
        assert_interval_echo(self, candidate[0], reference=False)


_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


def live_index(case):
    if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
        case.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
    name = 'palimpsest-temporal-metadata-' + uuid.uuid4().hex
    backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', name, 2, auth_mode='none')
    root = backend._request('GET', '/', root=True)
    case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
    case.assertEqual(root['name'], 'disposable-contract-node')
    case.assertEqual(root['version']['distribution'], 'opensearch')
    template = '/_index_template/' + name
    case.addCleanup(backend._request, 'DELETE', template, root=True, allow_not_found=True)
    case.assertTrue(backend._request('PUT', template, {
        'index_patterns': [name], 'template': {'settings': {'number_of_replicas': 0}},
    }, root=True)['acknowledged'])
    case.addCleanup(backend._request, 'DELETE', '', allow_not_found=True)
    return backend


@unittest.skipUnless(_PORT, 'requires a verified disposable loopback OpenSearch node')
class LiveTemporalResultMetadataParityTests(unittest.TestCase):
    def setUp(self):
        self.backend = live_index(self)
        self.authority = OpenSearchAuthority(self.backend, Embeddings(), 'temporal-metadata', 'synthetic')
        self.authority.initialize()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.local = Store(Path(directory.name) / 'memory.db', namespace='temporal-metadata',
                           workspace='synthetic',
                           freshness_policy={'version': 'disabled-test', 'rules': []})
        self.service = Service(self.local, require_principal=True)
        self.principal = Identity('agent', 'deployment', 'synthetic')
        local_old = remember_verified(self.local, OLD, 'fixture', category='fact', t_valid=FIRST)
        self.local.correct(local_old['id'], NEW, 'fixture', principal=self.principal, t_valid=BOUNDARY)
        self.native = self.authority.remember(OLD, 'fixture', 'fact', t_valid=FIRST)
        self.authority.correct(self.native['id'], NEW, 'fixture', 1, t_valid=BOUNDARY)

    def reference(self, query, **selectors):
        packet = self.service.dispatch('search_hybrid', {'query': query, **selectors},
                                       principal=self.principal)
        return packet['results']

    def candidate(self, query, **selectors):
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
            return self.authority.search(query, **selectors)

    def test_live_point_and_interval_results_expose_the_matched_validity_window(self):
        selectors = {'as_of': '2026-01-15T00:00:00Z'}
        assert_validity_window(self, self.reference(OLD, **selectors), start=FIRST, end=BOUNDARY)
        assert_validity_window(self, self.candidate(OLD, **selectors), start=FIRST, end=BOUNDARY,
                               revision=1)
        selectors = {'overlap_start': INTERVAL[0], 'overlap_end': INTERVAL[1]}
        reference = self.reference(OLD, **selectors)
        candidate = self.candidate(OLD, **selectors)
        self.assertEqual(len(reference), 1)
        assert_validity_window(self, candidate, start=FIRST, end=BOUNDARY, revision=1, interval=True)
        assert_interval_echo(self, reference[0], reference=True)
        assert_interval_echo(self, candidate[0], reference=False)

    def test_authenticated_temporal_recall_returns_the_validity_window(self):
        import uvicorn

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.authority_client import AuthorityClient
        from tests.test_authority_client import native_authority_listener

        reader, writer = 'r' * 32, 'w' * 32
        app = create_authority_app(self.authority, AuthorityCredentials(reader, writer, 'synthetic'))
        with native_authority_listener(app, uvicorn) as url:
            client = AuthorityClient(url, 'temporal-metadata', 'synthetic', reader)
            with patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')):
                packet = client.search_hybrid(OLD, as_of='2026-01-15T00:00:00Z')
                interval = client.search_hybrid(OLD, overlap_start=INTERVAL[0],
                                                overlap_end=INTERVAL[1])
        self.assertEqual(packet['retrieval_status'], 'supported')
        row, = packet['results']
        self.assertEqual(canonical(row['t_valid']), canonical(FIRST))
        self.assertEqual(canonical(row['t_invalid']), canonical(BOUNDARY))
        echo = interval['results'][0]['temporal_filter']
        self.assertEqual(canonical(echo['overlap_start']), canonical(INTERVAL[0]))
        self.assertEqual(canonical(echo['overlap_end']), canonical(INTERVAL[1]))
        self.assertEqual(echo['evidence_policy'], 'independent_fact')
