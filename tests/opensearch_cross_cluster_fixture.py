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
        self.url = f'http://{host}:{port}'
        self.source = self.backend(index)
        self.cluster_uuid = self.request('GET', '/')['cluster_uuid']
        case.assertIsInstance(self.cluster_uuid, str)
        case.assertNotIn(self.cluster_uuid.strip(), ('', '_na_'))
        self.assert_cluster()

    def backend(self, index):
        backend = NativeOpenSearchVectorStore(self.url, index, 2, auth_mode='none', timeout=60)
        # Never route fixture traffic through environment proxies or redirects.
        backend._tls_opener = build_opener(ProxyHandler({}), _NoRedirect()).open
        return backend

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
    evidence_source = evidence_destination = None
    attribution_source = attribution_destination = None

    def __init__(self, case, port, restore_host, repository, *, with_evidence=False, with_attribution=False):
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
        if with_evidence:
            self.evidence_source = self.source.backend(name + '-source-evidence')
            self.evidence_destination = self.target.backend(name + '-restored-evidence')
        if with_attribution:
            self.attribution_source = self.source.backend(name + '-source-attribution')
            self.attribution_destination = self.target.backend(name + '-restored-attribution')
        self.preflight()
        case.addCleanup(self._cleanup)

    def _cleanup(self):
        # Target indices are independent, but repository and source cleanup
        # must not proceed while any target index's absence is unverified.
        first_error = None
        for node, path, error_type in reversed(self._cleanup_steps):
            if node is self.target and error_type == 'index_not_found_exception':
                try:
                    node.cleanup(path, error_type)
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                continue
            if first_error is not None:
                raise first_error
            if node is self.source and path == self.snapshot_path and self.completed_snapshot is not None:
                node.assert_cluster()
                self.case.assertEqual(node.request('GET', path)['snapshots'], [self.completed_snapshot],
                                      'source snapshot changed before cleanup')
            node.cleanup(path, error_type)
        if first_error is not None:
            raise first_error

    def preflight(self):
        self.case.assertNotEqual(self.source.cluster_uuid, self.target.cluster_uuid, 'require distinct UUIDs')
        self.case.assertFalse(os.path.lexists(self.location), 'repository location already exists')
        for node in (self.source, self.target):
            node.assert_cluster()
            node.assert_absent(self.repo_path, 'repository_missing_exception')
            for index in self._indices(self.source) + self._indices(self.target):
                node.assert_absent('/' + index, 'index_not_found_exception')

    def _indices(self, node):
        evidence = self.evidence_source if node is self.source else self.evidence_destination
        attribution = self.attribution_source if node is self.source else self.attribution_destination
        return [backend.index for backend in (node.source, evidence, attribution) if backend is not None]

    def initialize(self, service):
        node = self.source
        node.assert_cluster()
        backend = service.backend
        self.case.assertTrue(any(backend is selected for selected in
                                 (node.source, self.evidence_source, self.attribution_source)
                                 if selected is not None))
        path = '/' + backend.index
        node.assert_absent(path, 'index_not_found_exception')
        self._cleanup_steps.append((node, path, 'index_not_found_exception'))
        service.initialize()
        settings = backend._request('PUT', '/_settings', {'index': {'number_of_replicas': 0}})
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

    def _check_shards(self, snapshot, indices):
        self.case.assertCountEqual(snapshot['indices'], indices)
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
            'indices': ','.join(self._indices(node)), 'ignore_unavailable': False,
            'include_global_state': False, 'partial': False,
        })
        snapshot = reply['snapshot']
        self.case.assertEqual(snapshot['snapshot'], 'point-in-time')
        self.case.assertIsInstance(snapshot['uuid'], str)
        self.case.assertTrue(snapshot['uuid'])
        self.case.assertEqual(snapshot['state'], 'SUCCESS')
        self.case.assertIs(snapshot['include_global_state'], False)
        self._check_shards(snapshot, self._indices(node))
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
        indices = self._indices(node)
        for index in indices:
            path = '/' + index
            node.assert_absent(path, 'index_not_found_exception')
            self._cleanup_steps.append((node, path, 'index_not_found_exception'))
        rename_pattern = '^' + self.source.source.index
        replacement = node.source.index
        suffixes = [suffix for suffix, backend in (('-evidence', self.evidence_source),
                                                  ('-attribution', self.attribution_source))
                    if backend is not None]
        if suffixes:
            rename_pattern += '(' + '|'.join(suffixes) + ')?'
            replacement += '$1'
        reply = node.request('POST', self.snapshot_path + '/_restore?wait_for_completion=true', {
            'indices': ','.join(self._indices(self.source)), 'ignore_unavailable': False,
            'include_global_state': False, 'include_aliases': False, 'partial': False,
            'rename_pattern': rename_pattern + '$', 'rename_replacement': replacement,
            'index_settings': {'index.number_of_replicas': 0},
        })
        self.case.assertEqual(reply['snapshot']['snapshot'], snapshot['snapshot'])
        self._check_shards(reply['snapshot'], indices)
