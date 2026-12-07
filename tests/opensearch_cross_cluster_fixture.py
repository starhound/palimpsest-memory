"""Cross-cluster snapshot custody for the two disposable CI nodes only."""
import os
import uuid
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from palimpsest.native_search_backends import NativeOpenSearchVectorStore, _NoRedirect
from tests.opensearch_restore_fixture import RestoreFixture


class _Node:
    request = RestoreFixture.request
    assert_absent = RestoreFixture.assert_absent
    cleanup = RestoreFixture.cleanup
    documents = RestoreFixture.documents
    index_settings = RestoreFixture.index_settings

    def __init__(self, case, host, port, role, index, repository):
        self.case = case
        self.name = f'disposable-{role}-node'
        self.repository = repository
        self.source = NativeOpenSearchVectorStore(f'http://{host}:{port}', index, 2,
                                                  auth_mode='none', timeout=60)
        # Never route fixture traffic through environment proxies or redirects.
        self.source._tls_opener = build_opener(ProxyHandler({}), _NoRedirect()).open
        self.cluster_uuid = self.request('GET', '/')['cluster_uuid']
        case.assertIsInstance(self.cluster_uuid, str)
        case.assertNotIn(self.cluster_uuid.strip(), ('', '_na_'))
        self.assert_cluster()

    def assert_cluster(self):
        root = self.request('GET', '/')
        self.case.assertEqual(root['name'], self.name)
        self.case.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.case.assertEqual(root['version']['distribution'], 'opensearch')
        self.case.assertEqual(root['cluster_uuid'], self.cluster_uuid)
        nodes = self.request('GET', '/_nodes/settings?filter_path=nodes.*.name,nodes.*.settings.path.repo')['nodes']
        self.case.assertEqual(len(nodes), 1)
        node, = nodes.values()
        self.case.assertEqual(node['name'], self.name)
        self.case.assertEqual(node['settings']['path']['repo'], [self.repository])


class CrossClusterFixture:
    def __init__(self, case, port, restore_host, repository):
        self.case = case
        case.assertIn(port, ('19273', '19274'), 'use the CI port or the isolated local rehearsal port')
        case.assertEqual(restore_host, '127.0.0.2')
        root = Path(repository)
        case.assertTrue(root.is_absolute(), 'set the exact shared disposable path.repo')
        case.assertEqual(str(root.resolve(strict=True)), repository)
        case.assertTrue(root.is_dir() and root.stat().st_uid == os.getuid())
        case.assertFalse(root.stat().st_mode & 0o077, 'shared path.repo must be private')
        name = 'palimpsest-cross-cluster-' + uuid.uuid4().hex
        self.location = str(root / name)
        self.repo_path = '/_snapshot/' + name
        self.snapshot_path = self.repo_path + '/point-in-time'
        self.completed_snapshot = None
        self._cleanup_steps = []
        self.source = _Node(case, '127.0.0.1', port, 'contract', name + '-source', repository)
        self.target = _Node(case, restore_host, port, 'restore', name + '-restored', repository)
        self.preflight()
        case.addCleanup(self._cleanup)

    def _cleanup(self):
        # Keep the source snapshot until destination custody is verified absent.
        # A failure intentionally stops this callback before any later deletion.
        for node, path, error_type in reversed(self._cleanup_steps):
            node.cleanup(path, error_type)

    def preflight(self):
        self.case.assertNotEqual(self.source.cluster_uuid, self.target.cluster_uuid, 'require distinct UUIDs')
        self.case.assertFalse(os.path.lexists(self.location), 'repository location already exists')
        for node in (self.source, self.target):
            node.assert_cluster()
            node.assert_absent(self.repo_path, 'repository_missing_exception')
            for endpoint in (self.source, self.target):
                node.assert_absent('/' + endpoint.source.index, 'index_not_found_exception')

    def initialize(self, service):
        node = self.source
        node.assert_cluster()
        self.case.assertIs(service.backend, node.source)
        path = '/' + node.source.index
        node.assert_absent(path, 'index_not_found_exception')
        self._cleanup_steps.append((node, path, 'index_not_found_exception'))
        service.initialize()
        settings = node.source._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
        self.case.assertIs(settings.get('acknowledged'), True)

    def _register(self, node, *, readonly):
        node.assert_cluster()
        node.assert_absent(self.repo_path, 'repository_missing_exception')
        if not readonly:
            self.case.assertFalse(os.path.lexists(self.location))
        self._cleanup_steps.append((node, self.repo_path, 'repository_missing_exception'))
        settings = {'location': self.location, 'readonly': str(readonly).lower()}
        reply = node.request('PUT', self.repo_path + '?verify=true', {'type': 'fs', 'settings': settings})
        self.case.assertIs(reply.get('acknowledged'), True)
        self.case.assertEqual(node.request('GET', self.repo_path), {
            self.repo_path.rsplit('/', 1)[-1]: {'type': 'fs', 'settings': settings},
        })

    def _check_shards(self, snapshot, index):
        self.case.assertEqual(snapshot['indices'], [index])
        shards = snapshot['shards']
        self.case.assertEqual(shards['failed'], 0)
        self.case.assertGreater(shards['successful'], 0)
        self.case.assertEqual(shards['successful'], shards['total'])

    def snapshot(self):
        self.case.assertIsNone(self.completed_snapshot)
        node = self.source
        self._register(node, readonly=False)
        node.assert_absent(self.snapshot_path, 'snapshot_missing_exception')
        self._cleanup_steps.append((node, self.snapshot_path, 'snapshot_missing_exception'))
        reply = node.request('PUT', self.snapshot_path + '?wait_for_completion=true', {
            'indices': node.source.index, 'ignore_unavailable': False,
            'include_global_state': False, 'partial': False,
        })
        snapshot = reply['snapshot']
        self.case.assertEqual(snapshot['snapshot'], 'point-in-time')
        self.case.assertIsInstance(snapshot['uuid'], str)
        self.case.assertTrue(snapshot['uuid'])
        self.case.assertEqual(snapshot['state'], 'SUCCESS')
        self.case.assertIs(snapshot['include_global_state'], False)
        self._check_shards(snapshot, node.source.index)
        self.case.assertEqual(node.request('GET', self.snapshot_path)['snapshots'], [snapshot])
        self.completed_snapshot = snapshot

    def restore(self):
        snapshot = self.completed_snapshot
        if snapshot is None:
            raise AssertionError('restore requires a verified source snapshot')
        self.source.assert_cluster()
        node = self.target
        self._register(node, readonly=True)
        self.case.assertEqual(node.request('GET', self.snapshot_path)['snapshots'], [snapshot])
        index = node.source.index
        path = '/' + index
        node.assert_absent(path, 'index_not_found_exception')
        self._cleanup_steps.append((node, path, 'index_not_found_exception'))
        reply = node.request('POST', self.snapshot_path + '/_restore?wait_for_completion=true', {
            'indices': self.source.source.index, 'ignore_unavailable': False,
            'include_global_state': False, 'include_aliases': False, 'partial': False,
            'rename_pattern': '^' + self.source.source.index + '$', 'rename_replacement': index,
            'index_settings': {'index.number_of_replicas': 0},
        })
        self.case.assertEqual(reply['snapshot']['snapshot'], self.completed_snapshot['snapshot'])
        self._check_shards(reply['snapshot'], index)
