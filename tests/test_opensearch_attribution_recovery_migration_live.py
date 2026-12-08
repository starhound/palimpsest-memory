"""Live explicit receipt migration onto a restored authority (disposable nodes).

Two identity-checked disposable OpenSearch nodes stand in for a source cluster
and a restored cluster. Memory rows and the source receipt archive are copied
as committed rows, not as a snapshot restore; the test therefore distinguishes
"copied rows between authorities" from a same-cluster restore. The migration
target is a fresh receipt index on the restored cluster.
"""
import copy
import json
import os
import unittest
import uuid
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_attribution import (
    AttributionRecoveryBinding,
    OpenSearchRetrievalAttribution,
    resolve_attribution_revision,
)
from palimpsest.opensearch_attribution_recovery import apply, plan
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_attribution import KEY
from tests.test_opensearch_authority import Embeddings

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
_RESTORE_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_PORT', _PORT)
_RESTORE_HOST = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST', '127.0.0.1')
_SKIP = 'requires both verified disposable loopback OpenSearch nodes'


@unittest.skipUnless(_PORT and _RESTORE_HOST, _SKIP)
class LiveAttributionReceiptMigrationTests(unittest.TestCase):
    def setUp(self):
        for value in (_PORT, _RESTORE_PORT):
            if (not value or not value.isascii() or not value.isdecimal()
                    or not 1 <= int(value) <= 65535 or _RESTORE_HOST == '127.0.0.1' and _PORT == _RESTORE_PORT):
                self.fail('disposable OpenSearch endpoints must be distinct TCP endpoints')

        def clean(backend, path, **kw):
            backend._request('DELETE', path, allow_not_found=True, **kw)
            result = backend._request('GET', path, allow_not_found=True, **kw)
            self.assertEqual(result.get('status'), 404)

        def index(host, port, name):
            backend = NativeOpenSearchVectorStore(f'http://{host}:{port}', name, 2, auth_mode='none')
            root = backend._request('GET', '/', root=True)
            self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
            self.assertEqual(root['version']['number'], '3.9.0')
            self.assertEqual(root['version']['distribution'], 'opensearch')
            template = '/_index_template/' + name
            self.addCleanup(clean, backend, template, root=True)
            self.assertIs(backend._request('PUT', template, {
                'index_patterns': [name],
                'template': {'settings': {'number_of_replicas': 0}}}, root=True)['acknowledged'], True)
            self.addCleanup(clean, backend, '')
            return backend

        suffix = uuid.uuid4().hex
        source_receipts_name = 'palimpsest-migration-receipts-' + suffix
        self.source_memory = index('127.0.0.1', _PORT, 'palimpsest-migration-source-' + suffix)
        self.source_receipts = index('127.0.0.1', _PORT, source_receipts_name)
        self.target_memory = index(_RESTORE_HOST, _RESTORE_PORT, 'palimpsest-migration-restored-' + suffix)
        # A restored archive keeps the source receipt index name and pins.
        self.restored_receipts = index(_RESTORE_HOST, _RESTORE_PORT, source_receipts_name)
        self.target_receipts = index(_RESTORE_HOST, _RESTORE_PORT, 'palimpsest-migration-target-' + suffix)

        self.source_authority = OpenSearchAuthority(self.source_memory, Embeddings(), 'migration', 'w')
        self.source_authority.initialize()
        self.source = OpenSearchRetrievalAttribution(self.source_authority, self.source_receipts, key=KEY)
        self.source.initialize()
        self.actor = Identity('live-migration-agent', 'live-migration-deployment', 'w')
        self.query = 'Cedar Observatory migration'
        self.content = self.query + ' has copper doors'
        self.row = self.source_authority.remember(self.content, 'live:fixture', 'fact',
                                                 request_id='live-migration-fact')
        item, = self.source.retrieve(self.query, as_of='2099-01-15T00:00:00Z',
                                     principal=self.actor)['attributions']
        self.event_id = item['attribution']['id']
        self.claim = self.source.attribution_feedback(
            self.event_id, usefulness=.5, factuality=1.0,
            request_id='live-migration-feedback', principal=self.actor)

        self.target_authority = OpenSearchAuthority(self.target_memory, Embeddings(), 'migration', 'w')
        self.target_authority.initialize()
        document = self.source_authority._read(self.row['id'])
        assert document is not None
        self.target_authority._write(self.row['id'], copy.deepcopy(document['_source']))
        self.target_authority.verify()
        self.assertNotEqual(self.source_authority._pin, self.target_authority._pin)

        src_cluster, src_uuid = self.source_authority._pin
        dst_cluster, dst_uuid = self.target_authority._pin
        assert all(isinstance(value, str) for value in (src_cluster, src_uuid, dst_cluster, dst_uuid))
        self.assertNotEqual(src_cluster, dst_cluster)  # two independent disposable clusters
        provisional = AttributionRecoveryBinding(
            (src_cluster, src_uuid), self.source_receipts.index,
            (dst_cluster, dst_uuid), (dst_cluster, 'unresolved-archive'))
        probe = OpenSearchRetrievalAttribution.for_recovery(
            self.target_authority, self.restored_receipts, key=KEY, binding=provisional)
        # Provision the restored archive with the source-bound mapping, then copy
        # the committed receipt rows. This is row copy, not snapshot restore.
        created = self.restored_receipts._request('PUT', '', {
            'settings': {'index': {'knn': True, 'knn.derived_source.enabled': False}},
            'mappings': probe._index._mapping()})
        self.assertIs(created.get('acknowledged'), True)
        archive_uuid = self.restored_receipts._request(
            'GET', '')[self.restored_receipts.index]['settings']['index']['uuid']
        self.binding = AttributionRecoveryBinding(
            (src_cluster, src_uuid), self.source_receipts.index,
            (dst_cluster, dst_uuid), (dst_cluster, archive_uuid))
        self.recovery = OpenSearchRetrievalAttribution.for_recovery(
            self.target_authority, self.restored_receipts, key=KEY, binding=self.binding)
        hits = self.source_receipts._request('POST', '/_search?allow_partial_search_results=false',
                                             {'size': 100, 'query': {'match_all': {}}})['hits']['hits']
        self.assertEqual(len(hits), 2)
        for hit in hits:
            self.assertEqual(self.restored_receipts._request(
                'PUT', '/_create/' + hit['_id'] + '?refresh=wait_for', copy.deepcopy(hit['_source'])).get(
                    'result'), 'created')
        self.recovery.verify()

        self.live = OpenSearchRetrievalAttribution(self.target_authority, self.target_receipts, key=KEY)
        self.live.initialize()
        self.target_pin = self.live._index._pin
        self.inventory = {
            'events': [{'id': self.event_id, 'agent': self.actor.agent,
                        'deployment': self.actor.deployment}],
            'feedback': [{'id': self.claim['id'], 'attribution_id': self.event_id,
                          'agent': self.actor.agent, 'deployment': self.actor.deployment}],
        }

    def documents(self, backend):
        return backend._request('POST', '/_search?allow_partial_search_results=false',
                                {'size': 200, 'query': {'match_all': {}}})['hits']['hits']

    def test_live_copied_rows_migrate_to_writable_target_authority(self):
        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('SQLite fallback forbidden')))
        source_memory = self.documents(self.source_memory)
        source_receipts = self.documents(self.source_receipts)
        archive = self.documents(self.restored_receipts)
        planned = plan(self.recovery, self.live, inventory=self.inventory,
                       target_receipts=self.target_pin)
        self.assertEqual((planned['status'], planned['counts']['create']), ('ready', 2))
        result = apply(planned, self.recovery, self.live, target_receipts=self.target_pin)
        self.assertEqual((result['status'], result['counts']['created']), ('applied', 2))
        self.assertIs(result['source_unchanged'], True)

        self.assertEqual(self.live.attribution_receipt(self.event_id, principal=self.actor),
                         self.recovery.attribution_receipt(self.event_id, principal=self.actor))
        self.assertEqual(self.live.feedback_receipt(self.event_id, self.claim['id'], principal=self.actor),
                         self.recovery.feedback_receipt(self.event_id, self.claim['id'], principal=self.actor))
        metadata = resolve_attribution_revision(self.live, self.event_id, principal=self.actor)
        self.assertEqual((metadata['id'], metadata['revision']), (self.row['id'], 1))
        follow_up = self.live.attribution_feedback(self.event_id, usefulness=.25,
                                                   request_id='live-target-follow-up', principal=self.actor)
        self.assertEqual(self.live.feedback_receipt(self.event_id, follow_up['id'],
                                                    principal=self.actor), follow_up)

        # Source cluster rows and the restored archive are byte-identical.
        self.assertEqual(self.documents(self.source_memory), source_memory)
        self.assertEqual(self.documents(self.source_receipts), source_receipts)
        self.assertEqual(self.documents(self.restored_receipts), archive)
        replay = plan(self.recovery, self.live, inventory=self.inventory,
                      target_receipts=self.target_pin)
        self.assertEqual((replay['status'], replay['counts']['unchanged']), ('noop', 2))
        before = self.documents(self.target_receipts)
        again = apply(replay, self.recovery, self.live, target_receipts=self.target_pin)
        self.assertEqual((again['status'], again['counts']['created']), ('noop', 0))
        self.assertEqual(self.documents(self.target_receipts), before)
        self.assertEqual(json.dumps(result).count(KEY.hex()), 0)

    def test_same_cluster_receipts_are_not_silently_rebound(self):
        # The original source index can be read only through its source-bound
        # recovery view; the restored authority's live view still refuses it.
        live_archive = OpenSearchRetrievalAttribution(self.target_authority, self.restored_receipts, key=KEY)
        with self.assertRaisesRegex(RuntimeError, 'verification failed'):
            live_archive.verify()
        self.assertEqual(self.documents(self.target_receipts), [])


if __name__ == '__main__':
    unittest.main()
