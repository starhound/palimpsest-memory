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

from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict
from palimpsest.opensearch_revision import correction_history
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
        start = '2024-01-01T00:00:00Z'
        first_edit = '2024-02-01T00:00:00Z'
        second_edit = '2024-03-01T00:00:00Z'
        original = source.remember('Copper Orchid charter', 'fixture:cross-cluster', t_valid=start)
        ident = original['id']
        middle = source.correct(ident, 'Steel Otter archive', 'fixture:first-edit', 1,
                                t_valid=first_edit, actor='fixture-writer', request_id='first-edit')
        retry = dict(ident=ident, content='Golden Orchid charter', source='fixture:second-edit',
                     expected_revision=2, t_valid=second_edit, actor='fixture-writer', request_id='second-edit')
        acknowledged = source.correct(**retry)
        self.assertEqual([row['revision'] for row in (original, middle, acknowledged)], [1, 2, 3])

        forgotten = source.remember('Forgotten Orchid ledger', 'fixture:forgotten', t_valid=start)['id']
        source.forget(forgotten, 1)
        expired = source.remember('Expired Orchid ledger', 'fixture:expired', t_valid=start)['id']
        expiry = source.set_retention(expired, first_edit, expected_revision=1)

        expected_row = source.inspect(ident)
        self.assertEqual([row['revision'] for row in expected_row['history']], [1, 2])
        expected_history = correction_history(source, ident)
        self.assertEqual(expected_history['event_count'], 2)
        self.assertEqual([event['request_id'] for event in expected_history['events']], ['first-edit', 'second-edit'])
        expected = fixture.source.documents(source.backend)
        self.assertEqual(set(expected), {ident, forgotten, expired})
        for row in expected.values():
            self.assertEqual((row['namespace'], row['workspace']), (namespace, workspace))
        self.assertEqual(expected[forgotten]['state'], 'forgotten')
        self.assertNotIn('content', expected[forgotten])
        self.assertEqual(expected[expired]['expires_at'], expiry['expires_at'])

        fixture.snapshot()
        later = source.remember('Cobalt Orchid after snapshot', 'fixture:after-snapshot')
        divergent = fixture.source.documents(source.backend)
        self.assertEqual(set(divergent), set(expected) | {later['id']})
        self.assertEqual({key: divergent[key] for key in expected}, expected)

        fixture.restore()
        restored = OpenSearchAuthority(fixture.target.source, Embeddings(), namespace, workspace)
        restored.verify()  # Read-only verification; never initialize the destination.
        settings = fixture.target.index_settings(restored.backend)
        self.assertEqual(settings['number_of_replicas'], '0')
        self.assertNotEqual(settings['uuid'], fixture.source.index_settings(source.backend)['uuid'])
        self.assertEqual(restored.inspect(ident), expected_row)
        self.assertEqual(correction_history(restored, ident), expected_history)
        self.assertEqual(restored.browse()['results'], [acknowledged])
        for when, query, revision in (
            (start, 'Copper Orchid charter', original),
            (first_edit, 'Steel Otter archive', middle),
            (second_edit, 'Golden Orchid charter', acknowledged),
        ):
            with self.subTest(as_of=when):
                # The middle revision has a different vector from the tip and
                # no matching terms in the tip, so lexical recall cannot find it.
                self.assertEqual(restored.search(query, as_of=when), [{
                    **revision, 'embedding_score': 1.0, 'score': 1.0,
                    'retrieval_method': 'opensearch-temporal-revision-vector-v1',
                }])
        self.assertEqual(restored.search('Steel Otter archive', overlap_start=first_edit,
                                         overlap_end=second_edit),
                         restored.search('Steel Otter archive', as_of=first_edit))
        self.assertEqual(restored.search('Steel Otter archive', as_of=second_edit), [])
        for unavailable, query in ((forgotten, 'Forgotten Orchid ledger'), (expired, 'Expired Orchid ledger')):
            with self.subTest(query=query):
                with self.assertRaisesRegex(ValueError, 'memory not available'):
                    restored.inspect(unavailable)
                self.assertEqual(restored.search(query, as_of=start), [])

        # The repository stays read-only on the destination. An exact replay
        # must return the acknowledged result without modifying the restored index.
        self.assertEqual(restored.correct(**retry), acknowledged)
        with self.assertRaises(WriteConflict):
            restored.correct(**{**retry, 'content': 'Changed synthetic payload'})
        self.assertEqual(correction_history(restored, ident), expected_history)
        for scope in (('foreign', workspace), (namespace, 'foreign')):
            with self.subTest(scope=scope):
                foreign = OpenSearchAuthority(restored.backend, Embeddings(), *scope)
                with self.assertRaisesRegex(ValueError, 'schema, model or scope does not match'):
                    foreign.inspect(ident)
        self.assertEqual(fixture.target.documents(restored.backend), expected)
        self.assertEqual(fixture.source.documents(source.backend), divergent)
