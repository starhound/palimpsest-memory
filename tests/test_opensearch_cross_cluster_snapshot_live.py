"""Opt-in transfer between the disposable contract and restore clusters.

Set PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER=1, PORT=19273 (CI) or
19274 (local rehearsal), and RESTORE_HOST=127.0.0.2 (both prefixed
PALIMPSEST_TEST_OPENSEARCH_). Set
PALIMPSEST_TEST_OPENSEARCH_REPOSITORY to the exact private path.repo on
both nodes. The launcher owns removal of that disposable filesystem root
once both processes have stopped.
"""
import os
import unittest

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.opensearch_cross_cluster_fixture import CrossClusterFixture
from tests.test_opensearch_authority import Embeddings


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER') == '1',
                     'requires explicit opt-in to disposable cross-cluster restore')
class CrossClusterSnapshotTests(unittest.TestCase):
    def test_readonly_target_restores_exact_point_in_time_rows(self):
        fixture = CrossClusterFixture(self, os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST'),
                                      os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY', ''))
        namespace, workspace = 'cross-cluster-test', 'synthetic'
        source = OpenSearchAuthority(fixture.source.source, Embeddings(), namespace, workspace)
        fixture.initialize(source)
        original = source.remember('Copper Orchid charter', 'fixture:cross-cluster')
        ident = original['id']
        expected_row = source.inspect(ident)
        expected = fixture.source.documents(source.backend)
        self.assertEqual(set(expected), {ident})
        self.assertEqual((expected[ident]['namespace'], expected[ident]['workspace']), (namespace, workspace))
        fixture.snapshot()
        later = source.remember('Cobalt Orchid after snapshot', 'fixture:after-snapshot')
        divergent = fixture.source.documents(source.backend)
        self.assertEqual(set(divergent), {ident, later['id']})
        self.assertEqual(divergent[ident], expected[ident])

        fixture.restore()
        restored = OpenSearchAuthority(fixture.target.source, Embeddings(), namespace, workspace)
        restored.verify()  # Read-only verification; never initialize the destination.
        settings = fixture.target.index_settings(restored.backend)
        self.assertEqual(settings['number_of_replicas'], '0')
        self.assertNotEqual(settings['uuid'], fixture.source.index_settings(source.backend)['uuid'])
        self.assertEqual(restored.inspect(ident), expected_row)
        self.assertEqual([row['id'] for row in restored.browse()['results']], [ident])
        for scope in (('foreign', workspace), (namespace, 'foreign')):
            with self.subTest(scope=scope):
                foreign = OpenSearchAuthority(restored.backend, Embeddings(), *scope)
                with self.assertRaisesRegex(ValueError, 'schema, model or scope does not match'):
                    foreign.inspect(ident)
        self.assertEqual(fixture.target.documents(restored.backend), expected)
        self.assertEqual(fixture.source.documents(source.backend), divergent)
