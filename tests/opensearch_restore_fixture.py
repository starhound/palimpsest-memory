"""Disposable resources for the native OpenSearch snapshot/restore contract."""
import uuid

from palimpsest.native_search_backends import NativeOpenSearchVectorStore


class RestoreFixture:
    def __init__(self, case, port, host):
        case.assertEqual(port, '19273', 'restore tests require exactly port 19273')
        case.assertIn(host, ('127.0.0.1', '127.0.0.2'), 'restore tests require an approved loopback address')
        self.case = case
        prefix = 'palimpsest-restore-' + uuid.uuid4().hex
        self.source = NativeOpenSearchVectorStore(f'http://{host}:{port}', prefix + '-source', 2,
                                                  auth_mode='none', timeout=60)
        self.destination = NativeOpenSearchVectorStore(f'http://{host}:{port}', prefix + '-restored', 2,
                                                       auth_mode='none', timeout=60)
        self.repo_path = '/_snapshot/' + prefix
        self.snapshot_path = self.repo_path + '/point-in-time'
        root = self.request('GET', '/')
        case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        case.assertEqual(root['version']['distribution'], 'opensearch')
        self.cluster_uuid = root['cluster_uuid']
        case.assertTrue(self.cluster_uuid and self.cluster_uuid != '_na_')
        nodes = self.request('GET', '/_nodes/settings?filter_path=nodes.*.name,nodes.*.settings.path.repo')['nodes']
        case.assertEqual(len(nodes), 1, 'snapshot test requires a disposable single node')
        case.assertTrue(next(iter(nodes.values())).get('settings', {}).get('path', {}).get('repo'),
                        f'{host}:{port} has no path.repo; start a separate disposable node with '
                        'a private writable path.repo before running this test')

    def request(self, method, path, body=None, **options):
        return self.source._request(method, path, body, root=True, **options)

    def assert_cluster(self):
        root = self.request('GET', '/')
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

    def initialize(self, authority):
        self.assert_cluster()
        path = '/' + self.source.index
        self.assert_absent(path, 'index_not_found_exception')
        self.case.addCleanup(self.cleanup, path, 'index_not_found_exception')
        authority.initialize()
        settings = self.source._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
        self.case.assertIs(settings.get('acknowledged'), True)
        self.case.assertEqual(self.index_settings(self.source)['number_of_replicas'], '0')

    def index_settings(self, backend):
        return backend._request('GET', '/_settings')[backend.index]['settings']['index']

    def assert_distinct_indices(self):
        source = self.index_settings(self.source)
        restored = self.index_settings(self.destination)
        self.case.assertNotEqual(source['uuid'], restored['uuid'])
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
        reply = self.request('PUT', self.snapshot_path + '?wait_for_completion=true', {
            'indices': self.source.index, 'ignore_unavailable': False,
            'include_global_state': False, 'partial': False,
        })
        snapshot = reply['snapshot']
        self.case.assertEqual(snapshot['state'], 'SUCCESS')
        self.case.assertEqual(snapshot['indices'], [self.source.index])
        self.case.assertIs(snapshot['include_global_state'], False)
        self.case.assertEqual(snapshot['shards']['failed'], 0)
        self.case.assertGreater(snapshot['shards']['successful'], 0)
        self.case.assertEqual(self.request('GET', self.snapshot_path)['snapshots'], [snapshot])
        print(f'Native snapshot {self.snapshot_path}: SUCCESS, source={self.source.index}', flush=True)

    def restore(self):
        self.assert_cluster()
        path = '/' + self.destination.index
        self.assert_absent(path, 'index_not_found_exception')
        self.case.addCleanup(self.cleanup, path, 'index_not_found_exception')
        reply = self.request('POST', self.snapshot_path + '/_restore?wait_for_completion=true', {
            'indices': self.source.index, 'ignore_unavailable': False,
            'include_global_state': False, 'include_aliases': False, 'partial': False,
            'rename_pattern': '^' + self.source.index + '$', 'rename_replacement': self.destination.index,
            'index_settings': {'index.number_of_replicas': 0},
        })
        restored = reply['snapshot']
        self.case.assertEqual(restored['indices'], [self.destination.index])
        self.case.assertEqual(restored['shards']['failed'], 0)
        self.case.assertGreater(restored['shards']['successful'], 0)
        self.case.assertEqual(restored['shards']['successful'], restored['shards']['total'])
        print(f'Native restore: target={self.destination.index}, shards={restored["shards"]}', flush=True)
