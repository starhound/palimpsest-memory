"""Coordinated inventory against two owned disposable OpenSearch clusters.

Set ``PALIMPSEST_TEST_OPENSEARCH_PORT`` (19273 for CI, 19274 for the isolated
local rehearsal), ``PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST`` (127.0.0.2) and
``PALIMPSEST_TEST_OPENSEARCH_REPOSITORY`` (the private shared ``path.repo``).
The two nodes must be distinct clusters with distinct cluster UUIDs; the test
creates only unique ``palimpsest-inventory-*`` indexes, one snapshot repository
and one snapshot, and removes them all.

This is not a cross-index transaction: authority is a real cross-cluster
snapshot restore, bsc is a same-cluster replacement, receipts/documents are
copied rows, and credentials/audit are their own writable contracts.
"""
import hashlib
import json
import os
import shutil
import unittest
import uuid
from pathlib import Path

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_sidecar_inventory import (
    SidecarInventoryRefused,
    apply,
    plan,
    replay_handle,
    seal_handle,
)

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
_HOST = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_RESTORE_HOST', '127.0.0.2')
_REPOSITORY = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY')
SCOPE = {'namespace': 'recovery', 'workspace': 'workspace'}
SIDECARS = ('authority', 'receipts', 'bsc', 'credentials', 'audit', 'documents')
SCHEMAS = {sidecar: 'palimpsest-inventory-' + sidecar + '-v1' for sidecar in SIDECARS}


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'),
                      allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def mapping(schema):
    return {'dynamic': 'strict',
            '_meta': {'schema': schema, **SCOPE},
            'properties': {'namespace': {'type': 'keyword'},
                           'workspace': {'type': 'keyword'},
                           'schema': {'type': 'keyword'},
                           'content': {'type': 'text'},
                           'revision': {'type': 'integer'},
                           'resource_id': {'type': 'keyword'},
                           'external_id': {'type': 'keyword'},
                           'source_id': {'type': 'keyword'},
                           'history': {'type': 'object', 'enabled': False}}}


def row(sidecar, ident, **extra):
    return {'namespace': 'recovery', 'workspace': 'workspace', 'schema': 'row',
            'content': ident, 'revision': 1, **extra}


ROWS = {sidecar: [(sidecar + '-1', row(sidecar, sidecar + '-1',
                                        history=[{'revision': 1}] if sidecar == 'authority' else []))]
        for sidecar in SIDECARS}


@unittest.skipUnless(_PORT and _REPOSITORY, 'requires the disposable OpenSearch pair')
class LiveSidecarInventoryTests(unittest.TestCase):
    def setUp(self):
        if not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        root = Path(_REPOSITORY)
        if not (root.is_absolute() and root.is_dir() and root.stat().st_uid == os.getuid()
                and not root.stat().st_mode & 0o077):
            self.fail('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY must be a private absolute path')
        self.url_source = f'http://127.0.0.1:{int(_PORT)}'
        self.url_target = f'http://{_HOST}:{int(_PORT)}'
        self.prefix = 'palimpsest-inventory-' + uuid.uuid4().hex
        self.repository = self.prefix + '-repo'
        self.snapshot = 'point-in-time'
        self.cleanup = []
        self.source = self.backend(self.url_source, self.prefix + '-probe')
        self.target = self.backend(self.url_target, self.prefix + '-probe')
        self.source_root = self.source._request('GET', '/', root=True)
        self.target_root = self.target._request('GET', '/', root=True)
        self.assertEqual(self.source_root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(self.target_root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertNotEqual(self.source_root['cluster_uuid'],
                            self.target_root['cluster_uuid'],
                            'the inventory test requires two distinct clusters')
        for store, url in ((self.source, self.url_source), (self.target, self.url_target)):
            template = '/_index_template/' + self.prefix
            store._request('PUT', template, {
                'index_patterns': [self.prefix + '*'],
                'template': {'settings': {'number_of_replicas': 0}},
            }, root=True)
            self.cleanup.append(('template', url, template))
        self.addCleanup(self._cleanup)

    def backend(self, url, index):
        return NativeOpenSearchVectorStore(url, index, 2, auth_mode='none', timeout=60)

    def _cleanup(self):
        first = None
        steps = [
            (self.target, f'/_snapshot/{self.repository}/{self.snapshot}'),
            (self.source, f'/_snapshot/{self.repository}/{self.snapshot}'),
            (self.target, f'/_snapshot/{self.repository}'),
            (self.source, f'/_snapshot/{self.repository}'),
        ]
        for store, path in reversed(steps):
            try:
                store._request('DELETE', path, root=True, allow_not_found=True)
            except Exception as exc:
                first = first or exc
        for index in reversed(self.cleanup):
            try:
                kind, url, name = index
                store = self.backend(url, self.prefix + '-probe')
                if kind == 'template':
                    store._request('DELETE', name, root=True, allow_not_found=True)
                else:
                    self.backend(url, name)._request('DELETE', '', allow_not_found=True)
            except Exception as exc:
                first = first or exc
        location = Path(_REPOSITORY) / self.repository
        root = Path(_REPOSITORY).resolve()
        if location.resolve().parent == root and location.is_dir():
            shutil.rmtree(location)
        if first is not None:
            raise first

    def index(self, store, name, rows, schema):
        backend = self.backend(store.base_url, name)
        backend._request('PUT', '', {'settings': {'index': {'number_of_replicas': 0}},
                                     'mappings': mapping(schema)}, allow_already_exists=True)
        self.cleanup.append(('index', store.base_url, name))
        for ident, source in rows:
            backend._request('PUT', f'/_doc/{ident}?refresh=wait_for', source)
        return name

    def read_rows(self, store, name):
        backend = self.backend(store.base_url, name)
        result = backend._request('POST', '/_search', {
            'size': 1000, 'track_total_hits': True,
            'query': {'bool': {'filter': [{'term': {'namespace': SCOPE['namespace']}},
                                          {'term': {'workspace': SCOPE['workspace']}}]}}})
        hits = result['hits']['hits']
        self.assertEqual(result['hits']['total']['value'], len(hits))
        rows = [(hit['_id'], hit['_source']) for hit in hits]
        return {'count': len(rows),
                'sha256': digest(sorted([ident, digest(source)] for ident, source in rows))}

    def pin(self, store, name):
        root = store._request('GET', '/', root=True)
        index = self.backend(store.base_url, name)._request('GET', '', allow_not_found=True)[name]
        return [root['cluster_uuid'], index['settings']['index']['uuid']]

    def create_repository(self, store):
        store._request('PUT', f'/_snapshot/{self.repository}', {
            'type': 'fs', 'settings': {'location': self.repository, 'compress': True},
        }, root=True)

    def test_inventory_classifies_and_applies_two_cluster_recovery(self):
        # Authority: a real cross-cluster snapshot restore.
        self.index(self.source, 'source-authority', ROWS['authority'], SCHEMAS['authority'])
        self.create_repository(self.source)
        self.create_repository(self.target)
        self.source._request('PUT', f'/_snapshot/{self.repository}/{self.snapshot}'
                                    '?wait_for_completion=true', {
            'indices': 'source-authority', 'include_global_state': False}, root=True)
        restored = self.target._request(
            'POST', f'/_snapshot/{self.repository}/{self.snapshot}/_restore'
                    '?wait_for_completion=true', {
                'indices': 'source-authority', 'include_global_state': False,
                'rename_pattern': '^source-authority$',
                'rename_replacement': 'target-authority',
                'ignore_unavailable': True}, root=True)
        self.assertIn('snapshot', restored)
        self.assertEqual(restored['snapshot']['shards']['failed'], 0)
        self.cleanup.append(('index', self.url_target, 'target-authority'))
        # The restored index carries a fresh target index UUID under the target cluster.
        self.assertNotEqual(self.pin(self.source, 'source-authority')[1],
                            self.pin(self.target, 'target-authority')[1])

        # Receipts and documents: copied rows across the cluster boundary.
        for sidecar in ('receipts', 'documents'):
            self.index(self.source, 'source-' + sidecar, ROWS[sidecar], SCHEMAS[sidecar])
            self.index(self.target, 'target-' + sidecar, [], SCHEMAS[sidecar])
        # BSC: a same-cluster replacement on the target cluster.
        self.index(self.target, 'source-bsc', ROWS['bsc'], SCHEMAS['bsc'])
        self.index(self.target, 'target-bsc', [], SCHEMAS['bsc'])
        # Credentials and audit use their own writable contracts.
        source_credentials = OpenSearchCredentialRegistry(
            self.backend(self.url_source, self.prefix + '-source-credentials'),
            'recovery', 'workspace')
        source_credentials.initialize()
        self.cleanup.append(('index', self.url_source, self.prefix + '-source-credentials'))
        source_credentials.provision('hermes', 'main', 'workspace', 'agent')
        target_credentials = OpenSearchCredentialRegistry(
            self.backend(self.url_target, self.prefix + '-target-credentials'),
            'recovery', 'workspace')
        target_credentials.initialize()
        self.cleanup.append(('index', self.url_target, self.prefix + '-target-credentials'))
        source_audit = OpenSearchAuditChain(
            self.backend(self.url_source, self.prefix + '-source-audit'),
            'recovery', 'workspace')
        source_audit.initialize()
        self.cleanup.append(('index', self.url_source, self.prefix + '-source-audit'))
        for request_id in ('source-one', 'source-two'):
            source_audit.append({'request_id': request_id, 'principal': 'source',
                                 'operation': 'fixture', 'resource': 'fixture',
                                 'outcome': 'ok', 'details': {'source_count': 1}})
        target_audit = OpenSearchAuditChain(
            self.backend(self.url_target, self.prefix + '-target-audit'),
            'recovery', 'workspace')
        target_audit.initialize()
        self.cleanup.append(('index', self.url_target, self.prefix + '-target-audit'))

        backends, descriptors = {}, []

        def descriptor(sidecar, source_index, target_index, source_store, target_store,
                       mechanism, schema):
            readback = self.read_rows(source_store, source_index)
            descriptors.append({
                'sidecar': sidecar,
                'source_index': source_index,
                'target_index': target_index,
                'source_pin': self.pin(source_store, source_index),
                'target_pin': self.pin(target_store, target_index),
                'scope': dict(SCOPE),
                'schema_generation': schema,
                'expected_source_rows': readback,
                'expected_lifetime': 'cutover',
                'quiescence': {'kind': 'fence', 'token': 'live-inventory-fence'},
                'mechanism': mechanism,
                **({'snapshot': {'repository': self.repository, 'name': self.snapshot}}
                   if mechanism == 'cross_cluster_snapshot_restore' else {}),
            })
            backends[sidecar] = {
                'source': self.backend(source_store.base_url, source_index),
                'target': self.backend(target_store.base_url, target_index)}

        descriptor('authority', 'source-authority', 'target-authority',
                   self.source, self.target, 'cross_cluster_snapshot_restore',
                   SCHEMAS['authority'])
        descriptor('receipts', 'source-receipts', 'target-receipts',
                   self.source, self.target, 'copied_rows', SCHEMAS['receipts'])
        descriptor('bsc', 'source-bsc', 'target-bsc',
                   self.target, self.target, 'same_cluster_replacement', SCHEMAS['bsc'])
        descriptor('documents', 'source-documents', 'target-documents',
                   self.source, self.target, 'copied_rows', SCHEMAS['documents'])
        for sidecar, source_index, target_index, service, target_service in (
                ('credentials', self.prefix + '-source-credentials',
                 self.prefix + '-target-credentials', source_credentials, target_credentials),
                ('audit', self.prefix + '-source-audit', self.prefix + '-target-audit',
                 source_audit, target_audit)):
            source_store = self.backend(self.url_source, source_index)
            readback = self.read_rows(source_store, source_index)
            descriptors.append({
                'sidecar': sidecar,
                'source_index': source_index,
                'target_index': target_index,
                'source_pin': list(service._pin if sidecar == 'credentials'
                                   else service.repository._pin),
                'target_pin': list(target_service._pin if sidecar == 'credentials'
                                   else target_service.repository._pin),
                'scope': dict(SCOPE),
                'schema_generation': (service._mapping() if sidecar == 'credentials'
                                      else service.repository._mapping())['_meta']['schema'],
                'expected_source_rows': readback,
                'expected_lifetime': 'cutover',
                'quiescence': {'kind': 'fence', 'token': 'live-inventory-fence'},
                'mechanism': 'writable_recovery',
            })
            backends[sidecar] = {
                'source': self.backend(self.url_source, source_index),
                'target': self.backend(self.url_target, target_index)}

        recovery = {'credentials': {'source': source_credentials,
                                    'target': target_credentials},
                    'audit': {'source': source_audit, 'target': target_audit}}

        class Fence:
            token = 'live-inventory-fence'

            def assert_held(self):
                return True

        planned = plan(fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        classes = {item['sidecar']: item['classification'] for item in planned['descriptors']}
        self.assertEqual(classes, {
            'authority': 'cross_cluster_snapshot_restore', 'receipts': 'copied_rows',
            'bsc': 'same_cluster_replacement', 'credentials': 'writable_recovery',
            'audit': 'writable_recovery', 'documents': 'copied_rows'})
        self.assertIs(planned['cross_index_atomicity'], False)

        source_events = source_audit.read()
        source_authority_sha = self.read_rows(self.source, 'source-authority')['sha256']
        report = apply(planned, fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                       backends=backends, recovery=recovery)
        self.assertEqual(report['status'], 'applied')
        by = {item['sidecar']: item for item in report['sidecars']}
        self.assertEqual(by['authority']['counts'],
                         {'source': 1, 'target': 1, 'written': 0})
        self.assertEqual(by['receipts']['counts']['written'], 1)
        self.assertEqual(by['bsc']['counts']['written'], 1)
        self.assertEqual(by['documents']['counts']['written'], 1)
        self.assertEqual(by['credentials']['counts']['written'], 1)
        self.assertEqual(by['audit']['counts']['written'], 1)
        for item in report['sidecars']:
            self.assertIs(item['source_unchanged'], True)
        self.assertEqual(self.read_rows(self.source, 'source-authority')['sha256'],
                         source_authority_sha)
        self.assertEqual(source_audit.read(), source_events)
        self.assertEqual(len(target_audit.read()), 1)
        principals = target_credentials.recovery_principals()
        self.assertEqual([(row['agent'], row['deployment']) for row in principals],
                         [('hermes', 'main')])
        target_token_hashes = {
            credential['token_hash']
            for document in self.read_raw(target_credentials.backend,
                                          self.prefix + '-target-credentials')
            for credential in document['credentials']}
        source_token_hashes = {
            credential['token_hash']
            for document in self.read_raw(source_credentials.backend,
                                          self.prefix + '-source-credentials')
            for credential in document['credentials']}
        self.assertFalse(target_token_hashes & source_token_hashes)

        # A sealed handle from the source is refused on the target until an explicit
        # migration decision; the decision rebinds it without echoing the seal.
        key = b'live-handle-key-0123456789abcdef'
        source_pin = tuple(descriptors[0]['source_pin'])
        target_pin = tuple(descriptors[0]['target_pin'])
        sealed = seal_handle(key, handle_id='live-receipt-handle', pin=source_pin)
        self.assertEqual(replay_handle(key, sealed, handle_id='live-receipt-handle',
                                       pin=source_pin)['status'], 'replayed')
        with self.assertRaises(SidecarInventoryRefused):
            replay_handle(key, sealed, handle_id='live-receipt-handle', pin=target_pin)
        rebound = replay_handle(key, sealed, handle_id='live-receipt-handle', pin=target_pin,
                                migration={'contract_version':
                                           'opensearch-sealed-handle-migration-v1',
                                           'handle_id': 'live-receipt-handle',
                                           'source_pin': list(source_pin),
                                           'target_pin': list(target_pin),
                                           'decision': 'explicit-reissue'})
        self.assertIs(rebound['bound_to_migration'], True)
        self.assertNotIn(sealed, repr(rebound))

    def read_raw(self, store, index):
        result = store._request('POST', '/_search', {
            'size': 1000, 'track_total_hits': True,
            'query': {'bool': {'filter': [{'term': {'namespace': SCOPE['namespace']}},
                                          {'term': {'workspace': SCOPE['workspace']}}]}}})
        return [hit['_source'] for hit in result['hits']['hits']]

    def test_wrong_pin_and_divergence_are_refused_live(self):
        self.index(self.source, 'source-authority', ROWS['authority'], SCHEMAS['authority'])
        self.index(self.target, 'target-authority', [], SCHEMAS['authority'])
        base = {
            'sidecar': 'authority', 'source_index': 'source-authority',
            'target_index': 'target-authority',
            'source_pin': self.pin(self.source, 'source-authority'),
            'target_pin': self.pin(self.target, 'target-authority'),
            'scope': dict(SCOPE), 'schema_generation': SCHEMAS['authority'],
            'expected_source_rows': self.read_rows(self.source, 'source-authority'),
            'expected_lifetime': 'cutover',
            'quiescence': {'kind': 'fence', 'token': 'live-inventory-fence'},
            'mechanism': 'copied_rows'}
        backends = {sidecar: {'source': self.backend(self.url_source,
                                                     'source-' + sidecar),
                              'target': self.backend(self.url_target,
                                                     'target-' + sidecar)}
                    for sidecar in SIDECARS}
        for sidecar in SIDECARS[1:]:
            self.index(self.source, 'source-' + sidecar, ROWS[sidecar], SCHEMAS[sidecar])
            self.index(self.target, 'target-' + sidecar, [], SCHEMAS[sidecar])
        descriptors = []
        for sidecar in SIDECARS:
            item = dict(base, sidecar=sidecar, source_index='source-' + sidecar,
                        target_index='target-' + sidecar,
                        schema_generation=SCHEMAS[sidecar],
                        expected_source_rows=self.read_rows(self.source,
                                                            'source-' + sidecar))
            item['source_pin'] = self.pin(self.source, 'source-' + sidecar)
            item['target_pin'] = self.pin(self.target, 'target-' + sidecar)
            descriptors.append(item)

        class Fence:
            token = 'live-inventory-fence'

            def assert_held(self):
                return True

        broken = copy_descriptor(descriptors[0])
        broken['source_pin'] = [self.source_root['cluster_uuid'], 'never-observed-index']
        with self.assertRaises(SidecarInventoryRefused) as caught:
            plan(fence=Fence(), scope=dict(SCOPE), descriptors=[broken, *descriptors[1:]],
                 backends=backends)
        self.assertIn('never-observed-index', str(caught.exception))

        self.backend(self.url_target, 'target-authority')._request(
            'PUT', '/_doc/divergent?refresh=wait_for', row('authority', 'divergent'))
        with self.assertRaises(SidecarInventoryRefused) as caught:
            plan(fence=Fence(), scope=dict(SCOPE), descriptors=descriptors,
                 backends=backends)
        self.assertIn('copied-row divergence', str(caught.exception))
        self.assertEqual(self.read_rows(self.target, 'target-authority')['count'], 1)


def copy_descriptor(value):
    return {key: (dict(item) if isinstance(item, dict) else
                  list(item) if isinstance(item, list) else item)
            for key, item in value.items()}


if __name__ == '__main__':
    unittest.main()
