"""Disposable resources for the native OpenSearch snapshot/restore contract."""
import os
import uuid
from pathlib import Path

from palimpsest.native_search_backends import NativeOpenSearchVectorStore


class RestoreFixture:
    def __init__(self, case, port, host, *, with_evidence=False):
        case.assertEqual(port, '19273', 'restore tests require exactly port 19273')
        node_names = {'127.0.0.1': 'disposable-contract-node', '127.0.0.2': 'disposable-restore-node'}
        case.assertIn(host, node_names, 'restore tests require an approved loopback address')
        isolated = os.environ.get('PALIMPSEST_REQUIRE_ISOLATED_RESTORE') == '1'
        if isolated:
            case.assertEqual(host, '127.0.0.2', 'strict acceptance requires a separate restore node')
        self.case = case
        self.node_name = node_names[host]
        prefix = 'palimpsest-restore-' + uuid.uuid4().hex

        def backend(suffix):
            return NativeOpenSearchVectorStore(f'http://{host}:{port}', prefix + suffix, 2,
                                               auth_mode='none', timeout=60)

        self.source, self.destination = backend('-source'), backend('-restored')
        self.index_pairs = [(self.source, self.destination)]
        self.rename_pattern = '^' + self.source.index + '$'
        self.rename_replacement = self.destination.index
        if with_evidence:
            self.evidence_source, self.evidence_destination = backend('-source-evidence'), backend('-restored-evidence')
            self.index_pairs.append((self.evidence_source, self.evidence_destination))
            self.rename_pattern = '^' + self.source.index + '(-evidence)?$'
            self.rename_replacement += '$1'
        self.repo_path = '/_snapshot/' + prefix
        self.snapshot_path = self.repo_path + '/point-in-time'
        root = self.request('GET', '/')
        case.assertEqual(root['name'], self.node_name)
        case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        case.assertEqual(root['version']['distribution'], 'opensearch')
        self.cluster_uuid = root['cluster_uuid']
        case.assertIsInstance(self.cluster_uuid, str)
        case.assertNotIn(self.cluster_uuid, ('', '_na_'))
        if isolated:
            crud = NativeOpenSearchVectorStore(f'http://127.0.0.1:{port}', self.source.index, 2,
                                              auth_mode='none', timeout=10)
            crud_root = crud._request('GET', '/', root=True)
            case.assertEqual(crud_root['name'], node_names['127.0.0.1'])
            case.assertEqual(crud_root['cluster_name'], root['cluster_name'])
            case.assertEqual(crud_root['version']['distribution'], 'opensearch')
            crud_uuid = crud_root['cluster_uuid']
            case.assertIsInstance(crud_uuid, str)
            case.assertNotIn(crud_uuid, ('', '_na_'))
            case.assertNotEqual(crud_uuid, self.cluster_uuid, 'restore and CRUD clusters must have distinct UUIDs')
        nodes = self.request('GET', '/_nodes/settings?filter_path=nodes.*.name,nodes.*.settings.path.repo')['nodes']
        case.assertEqual(len(nodes), 1, 'snapshot test requires a disposable single node')
        expected_repo = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_REPOSITORY', '')
        case.assertTrue(expected_repo and Path(expected_repo).is_absolute(), 'set the exact disposable path.repo')
        private_root = Path(expected_repo)
        case.assertEqual(private_root.resolve(strict=True), private_root)
        case.assertTrue(private_root.is_dir() and private_root.stat().st_uid == os.getuid())
        case.assertFalse(private_root.stat().st_mode & 0o077, 'path.repo must be private')
        node, = nodes.values()
        case.assertEqual(node['name'], self.node_name)
        case.assertEqual(node.get('settings', {}).get('path', {}).get('repo'), [expected_repo])

    def request(self, method, path, body=None, **options):
        return self.source._request(method, path, body, root=True, **options)

    def assert_cluster(self):
        root = self.request('GET', '/')
        self.case.assertEqual(root['name'], self.node_name)
        self.case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.case.assertEqual(root['version']['distribution'], 'opensearch')
        self.case.assertEqual(root['cluster_uuid'], self.cluster_uuid)

    def assert_absent(self, path, error_type):
        missing = self.request('GET', path, allow_not_found=True)
        self.case.assertEqual(missing.get('status'), 404)
        self.case.assertEqual(missing.get('error', {}).get('type'), error_type)

    def cleanup(self, path, error_type):
        self.assert_cluster()
        reply = self.request('DELETE', path, allow_not_found=True)
        if reply.get('status') != 404:
            self.case.assertIs(reply.get('acknowledged'), True)
        self.assert_absent(path, error_type)
        print(f'Cleanup verified: GET {path} -> 404', flush=True)

    def initialize(self, service):
        self.assert_cluster()
        backend = service.backend
        self.case.assertIn(backend, [source for source, _ in self.index_pairs])
        path = '/' + backend.index
        self.assert_absent(path, 'index_not_found_exception')
        self.case.addCleanup(self.cleanup, path, 'index_not_found_exception')
        service.initialize()
        settings = backend._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
        self.case.assertIs(settings.get('acknowledged'), True)
        self.case.assertEqual(self.index_settings(backend)['number_of_replicas'], '0')

    def index_settings(self, backend):
        return backend._request('GET', '/_settings')[backend.index]['settings']['index']

    def assert_distinct_indices(self):
        settings = [self.index_settings(backend) for pair in self.index_pairs for backend in pair]
        self.case.assertEqual(len({index['uuid'] for index in settings}), len(settings))
        for restored in settings[1::2]:
            self.case.assertEqual(restored['number_of_replicas'], '0')

    def documents(self, backend):
        reply = backend._request('GET', '/_search?allow_partial_search_results=false', {
            'size': 10, 'track_total_hits': True, 'query': {'match_all': {}},
        })
        self.case.assertIs(reply.get('timed_out'), False)
        self.case.assertEqual(reply['_shards']['failed'], 0)
        hits = reply['hits']['hits']
        self.case.assertEqual(reply['hits']['total'], {'value': len(hits), 'relation': 'eq'})
        self.case.assertTrue(all(hit['_index'] == backend.index for hit in hits))
        docs = {hit['_id']: hit['_source'] for hit in hits}
        self.case.assertEqual(len(docs), len(hits))
        return docs

    def snapshot(self):
        self.assert_cluster()
        self.assert_absent(self.repo_path, 'repository_missing_exception')
        self.case.addCleanup(self.cleanup, self.repo_path, 'repository_missing_exception')
        location = self.repo_path.rsplit('/', 1)[-1]
        repo = {'type': 'fs', 'settings': {'location': location}}
        reply = self.request('PUT', self.repo_path + '?verify=true', repo)
        self.case.assertIs(reply.get('acknowledged'), True)
        self.case.assertEqual(self.request('GET', self.repo_path), {location: repo})

        self.assert_absent(self.snapshot_path, 'snapshot_missing_exception')
        self.case.addCleanup(self.cleanup, self.snapshot_path, 'snapshot_missing_exception')
        sources = [source.index for source, _ in self.index_pairs]
        reply = self.request('PUT', self.snapshot_path + '?wait_for_completion=true', {
            'indices': ','.join(sources), 'ignore_unavailable': False,
            'include_global_state': False, 'partial': False,
        })
        snapshot = reply['snapshot']
        self.case.assertEqual(snapshot['state'], 'SUCCESS')
        self.case.assertCountEqual(snapshot['indices'], sources)
        self.case.assertIs(snapshot['include_global_state'], False)
        self.case.assertEqual(snapshot['shards']['failed'], 0)
        self.case.assertGreaterEqual(snapshot['shards']['successful'], len(sources))
        self.case.assertEqual(snapshot['shards']['successful'], snapshot['shards']['total'])
        self.case.assertEqual(self.request('GET', self.snapshot_path)['snapshots'], [snapshot])
        print(f'Native snapshot {self.snapshot_path}: SUCCESS, sources={sources}', flush=True)

    def restore(self):
        self.assert_cluster()
        sources = [source.index for source, _ in self.index_pairs]
        destinations = [destination.index for _, destination in self.index_pairs]
        for index in destinations:
            self.assert_absent('/' + index, 'index_not_found_exception')
        for index in destinations:
            self.case.addCleanup(self.cleanup, '/' + index, 'index_not_found_exception')
        reply = self.request('POST', self.snapshot_path + '/_restore?wait_for_completion=true', {
            'indices': ','.join(sources), 'ignore_unavailable': False,
            'include_global_state': False, 'include_aliases': False, 'partial': False,
            'rename_pattern': self.rename_pattern, 'rename_replacement': self.rename_replacement,
            'index_settings': {'index.number_of_replicas': 0},
        })
        restored = reply['snapshot']
        self.case.assertCountEqual(restored['indices'], destinations)
        self.case.assertEqual(restored['shards']['failed'], 0)
        self.case.assertGreaterEqual(restored['shards']['successful'], len(destinations))
        self.case.assertEqual(restored['shards']['successful'], restored['shards']['total'])
        print(f'Native restore: targets={destinations}, shards={restored["shards"]}', flush=True)
