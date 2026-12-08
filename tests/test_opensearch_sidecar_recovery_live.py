"""Writable staged cutover against a disposable OpenSearch node.

This is a same-cluster, distinct-index cutover for the credential and audit
sidecars. It is not a cross-cluster restore and not a cross-index transaction.
Other sidecars use explicit adapter receipts because their rebuild/resync
policies belong to the operator's connector implementation.
"""
import hashlib
import json
import os
import unittest
import uuid

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_sidecar_recovery import CONTRACT_VERSION, apply, plan

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@unittest.skipUnless(_PORT, 'requires an explicit disposable loopback OpenSearch port')
class LiveSidecarRecoveryTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        self.prefix = 'palimpsest-sidecar-' + uuid.uuid4().hex
        self.cleanups = []

        def backend(suffix):
            name = self.prefix + '-' + suffix
            store = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', name, 2,
                                                auth_mode='none', timeout=30)
            template = '/_index_template/' + name
            self.addCleanup(store._request, 'DELETE', template, root=True, allow_not_found=True)
            result = store._request('PUT', template, {
                'index_patterns': [name],
                'template': {'settings': {'number_of_replicas': 0}},
            }, root=True)
            self.assertEqual(result.get('acknowledged'), True)
            return store

        def owned(service):
            root = service.backend._request('GET', '/', root=True)
            self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
            self.assertEqual(root['version']['distribution'], 'opensearch')
            self.cleanups.append(service.backend)
            service.initialize()
            return service

        self.source_credentials = owned(OpenSearchCredentialRegistry(
            backend('source-credentials'), 'recovery', 'workspace'))
        self.target_credentials = owned(OpenSearchCredentialRegistry(
            backend('target-credentials'), 'recovery', 'workspace'))
        self.source_audit = owned(OpenSearchAuditChain(
            backend('source-audit'), 'recovery', 'workspace'))
        self.target_audit = owned(OpenSearchAuditChain(
            backend('target-audit'), 'recovery', 'workspace'))
        self.addCleanup(self._cleanup)
        self.source_credentials.provision('recovery-agent', 'main', 'workspace', 'agent')
        self.source_audit.append({'request_id': 'source-one', 'principal': 'source',
                                  'operation': 'fixture', 'resource': 'fixture',
                                  'outcome': 'ok', 'details': {'source_sha256': 'a' * 64}})
        self.source_audit.append({'request_id': 'source-two', 'principal': 'source',
                                  'operation': 'fixture', 'resource': 'fixture',
                                  'outcome': 'ok', 'details': {'source_count': 2}})

    def _cleanup(self):
        first = None
        for backend_service in reversed(self.cleanups):
            try:
                backend_service._request('DELETE', '', allow_not_found=True)
            except Exception as exc:
                first = first or exc
        if first is not None:
            raise first

    def _identities(self):
        source = {
            'credentials': self.source_credentials._pin,
            'audit': self.source_audit.repository._pin,
            'authority': ('source-cluster', 'source-authority'),
            'receipts': ('source-cluster', 'source-receipts'),
            'bsc': ('source-cluster', 'source-bsc'),
            'documents': ('source-cluster', 'source-documents'),
        }
        target = {
            'credentials': self.target_credentials._pin,
            'audit': self.target_audit.repository._pin,
            'authority': ('target-cluster', 'target-authority'),
            'receipts': ('target-cluster', 'target-receipts'),
            'bsc': ('target-cluster', 'target-bsc'),
            'documents': ('target-cluster', 'target-documents'),
        }
        return source, target

    def test_staged_writable_cutover_reissues_target_credentials_and_links_audit(self):
        source, target = self._identities()
        self.assertNotEqual(source['credentials'], target['credentials'])
        self.assertNotEqual(source['audit'], target['audit'])
        rows = [{'id': 'memory-1', 'sha256': 'a' * 64, 'content': 'Copper Orchid'}]
        bsc_receipt = {'status': 'rebuilt', 'count': 1, 'digest': digest(rows)}
        document_receipt = {'status': 'resynced', 'count': 1, 'digest': '9' * 64}
        receipt_receipt = {'status': 'applied', 'created': 1, 'unchanged': 0}
        adapters = {
            'credentials': {'source': self.source_credentials, 'target': self.target_credentials},
            'audit': {'source': self.source_audit, 'target': self.target_audit},
            'bsc': {'rows': lambda: [dict(row) for row in rows],
                    'rebuild': lambda value: dict(bsc_receipt),
                    'readback': lambda: dict(bsc_receipt)},
            'documents': {'resync': lambda: dict(document_receipt),
                          'readback': lambda: dict(document_receipt)},
            'receipts': {'plan': lambda: {'status': 'ready'},
                         'apply': lambda value: dict(receipt_receipt),
                         'readback': lambda: dict(receipt_receipt)},
        }
        manifest_items = [
            {'sidecar': 'authority', 'id': 'memory-1', 'sha256': 'a' * 64, 'count': 1},
            {'sidecar': 'credentials', 'id': 'recovery-agent', 'sha256': 'b' * 64, 'count': 1},
            {'sidecar': 'audit', 'id': 'source-audit', 'sha256': 'c' * 64, 'count': 2},
            {'sidecar': 'bsc', 'id': 'bsc', 'sha256': 'd' * 64, 'count': 1},
            {'sidecar': 'documents', 'id': 'connector', 'sha256': 'e' * 64, 'count': 1},
            {'sidecar': 'receipts', 'id': 'receipt', 'sha256': 'f' * 64, 'count': 1},
        ]
        manifest = {'contract_version': CONTRACT_VERSION,
                    'scope': {'namespace': 'recovery', 'workspace': 'workspace'},
                    'source_identity': {key: list(value) for key, value in source.items()},
                    'target_identity': {key: list(value) for key, value in target.items()},
                    'items': manifest_items}
        manifest['manifest_digest'] = digest(manifest)

        class Fence:
            token = 'live-recovery-fence'

            def assert_held(self):
                return True

        planned = plan(fence=Fence(), source=source, target=target, manifest=manifest,
                       adapters=adapters)
        source_events = self.source_audit.read()
        result = apply(planned, fence=Fence(), source=source, target=target, adapters=adapters)
        self.assertEqual(result['status'], 'applied')
        self.assertEqual(self.source_audit.read(), source_events)
        self.assertEqual([event['request_id'] for event in self.target_audit.read()],
                         ['recovery-genesis:' + manifest['manifest_digest']])
        self.assertEqual(len(self.target_credentials.recovery_principals()), 1)
        token = result['stages'][0]['tokens_issued'][0]['token']
        principal = self.target_credentials.authenticate(token)
        self.assertEqual((principal.agent, principal.deployment, principal.role),
                         ('recovery-agent', 'main', 'agent'))
        from palimpsest.security import AuthenticationError

        with self.assertRaises(AuthenticationError):
            self.source_credentials.authenticate(token)


if __name__ == '__main__':
    unittest.main()
