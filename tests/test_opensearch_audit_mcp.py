import json
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.opensearch_audit import OpenSearchAuditChain
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class Registry:
    namespace, workspace = 'vm', 'default'

    def authenticate(self, token, workspace=None):
        roles = {'r'*32: 'agent', 'w'*32: 'read-write', 'a'*32: 'admin'}
        if token not in roles or workspace != self.workspace:
            raise AuthenticationError('unauthorized')
        return Principal('principal-' + roles[token], 'agent', 'deployment', workspace, roles[token], 'credential')


class AuditMcpTests(unittest.TestCase):
    def setUp(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        self.store.initialize()
        self.chain = OpenSearchAuditChain(Fixture(), 'vm', 'default')
        self.chain.initialize()
        self.credentials = OpenSearchAuthorityCredentialAdapter(Registry())

    def client(self, **options):
        app = create_authority_app(self.store, self.credentials, audit_chain=self.chain, **options)
        return TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 1234))

    def call(self, client, name, args=None, token='w'*32):
        response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream', 'Authorization': 'Bearer ' + token}, json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args or {}}})
        self.assertEqual(response.status_code, 200)
        return response.json()['result']

    def test_confirmed_write_appends_content_free_event(self):
        with self.client() as client:
            result = self.call(client, 'memory_remember', {'content':'private content', 'source':'fixture'})
            self.assertFalse(result.get('isError'), result)
        events = self.chain.read()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['principal'], 'principal-read-write')
        self.assertEqual(events[0]['outcome'], 'confirmed')
        self.assertNotIn('private content', str(events))

    def test_checkpoint_admin_only_and_trusted_verifier(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.generate()
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        with self.client(audit_checkpoint_signer=lambda: self.chain.checkpoint(private), audit_checkpoint_verifier=lambda checkpoint: self.chain.verify(checkpoint, public)) as client:
            self.assertTrue(self.call(client, 'memory_audit_checkpoint').get('isError'))
            signed_result = self.call(client, 'memory_audit_checkpoint', token='a'*32)
            self.assertFalse(signed_result.get('isError'), signed_result)
            signed = signed_result.get('structuredContent') or json.loads(signed_result['content'][0]['text'])
            verify_result = self.call(client, 'memory_audit_verify', {'checkpoint': signed}, token='r'*32)
            report = verify_result.get('structuredContent') or json.loads(verify_result['content'][0]['text'])
            self.assertTrue(report['valid'])
            self.assertTrue(report['anchored'])
            self.assertTrue(self.call(client, 'memory_audit_verify', {'checkpoint': signed, 'public_key': public.decode()}, token='r'*32).get('isError'))

    def test_append_failure_reports_confirmed_write(self):
        with self.client() as client, patch.object(self.chain, 'append', side_effect=RuntimeError('secret exception')), self.assertLogs('palimpsest.authority.audit', level='WARNING') as logs:
            result = self.call(client, 'memory_remember', {'content':'private content', 'source':'fixture'})
            self.assertTrue(result.get('isError'))
            self.assertIn('write confirmed but audit append failed', str(result))
            self.assertNotIn('private content', str(result))
            self.assertNotIn('secret exception', str(result))
            self.assertEqual(len(self.store.browse(20, 0)['results']), 1)
        self.assertEqual(json.loads(logs.records[-1].getMessage())['phase'], 'write_confirmed_audit_not_confirmed')
