import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
)
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_credentials import CredentialRegistryUnavailable
from palimpsest.security import AuthenticationError
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class NativeMcpRegistryErrorTests(unittest.TestCase):
    def setUp(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        self.store.initialize()
        self.registry = SimpleNamespace(namespace='vm', workspace='default', authenticate=Mock(), list=Mock())
        self.runtime = SimpleNamespace(scope=('vm', 'default'), resolve_source=Mock(),
                                       read_documents=Mock(), read_document=Mock())
        app = create_authority_app(self.store, OpenSearchAuthorityCredentialAdapter(self.registry),
                                   document_runtime=self.runtime)
        self.client = self.enterContext(TestClient(app, base_url='http://127.0.0.1:15301',
                                                   client=('127.0.0.1', 12345), raise_server_exceptions=False))

    def call(self, name, arguments=None):
        return self.client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                'Authorization': 'Bearer fixture-token'}, json={'jsonrpc': '2.0', 'id': 1,
                                'method': 'tools/call', 'params': {'name': name, 'arguments': arguments or {}}})

    def test_native_document_results_require_matching_source_on_the_wire(self):
        admission = SimpleNamespace(role='agent')
        principal = SimpleNamespace(role='agent', workspace='default')
        handle = object()
        document = {'document_id': 'fixture-document', 'content': 'fixture-private-body',
                    'path': 'fixture-private-path'}
        for name, reader, extra, payload in (
            ('source_documents', self.runtime.read_documents, {}, {'documents': [document]}),
            ('source_document', self.runtime.read_document, {'document_id': 'fixture-document'}, document),
        ):
            for binding in ({}, {'source_id': 'other'}, {'source_id': None},
                            {'source_id': ['fixture']}, {'source_id': 'fixture'}):
                with self.subTest(tool=name, binding=binding):
                    self.registry.authenticate.reset_mock()
                    self.registry.authenticate.side_effect = [admission, principal]
                    self.runtime.resolve_source.reset_mock()
                    self.runtime.resolve_source.return_value = handle
                    reader.reset_mock()
                    reader.return_value = {**payload, **binding}
                    response = self.call(name, {'source_id': 'fixture', **extra})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([entry.kwargs for entry in self.registry.authenticate.call_args_list],
                                     [{'workspace': 'default'}] * 2)
                    self.assertEqual([entry.args for entry in self.registry.authenticate.call_args_list],
                                     [('fixture-token',)] * 2)
                    self.runtime.resolve_source.assert_called_once_with(principal, 'fixture')
                    reader.assert_called_once_with(principal, handle, *extra.values())
                    if binding == {'source_id': 'fixture'}:
                        self.assertEqual(response.json()['result']['structuredContent'], reader.return_value)
                    else:
                        self.assertEqual(response.json(), {
                            'jsonrpc': '2.0', 'id': 1, 'result': {
                                'isError': True, 'content': [{'type': 'text', 'text':
                                    f'Error executing tool {name}: source or document unavailable'}],
                            },
                        })

    def test_admission_distinguishes_unavailable_registry_from_denial(self):
        for error, status, body, challenge in (
            (CredentialRegistryUnavailable, 503, 'authority_unavailable', None),
            (AuthenticationError, 401, 'unauthorized', 'Bearer'),
        ):
            with self.subTest(error=error), patch.object(self.store, 'browse') as browse:
                self.registry.authenticate.reset_mock(side_effect=True)
                self.registry.authenticate.side_effect = error('fixture-private-detail')
                response = self.call('memory_browse')
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json(), {'error': body})
                self.assertEqual(response.headers.get('www-authenticate'), challenge)
                self.registry.authenticate.assert_called_once_with('fixture-token', workspace='default')
                browse.assert_not_called()

    def test_tool_reauth_fails_closed_with_sanitized_distinct_errors(self):
        for name, arguments, operation in (
            ('memory_browse', {}, (self.store, 'browse')),
            ('memory_correct', {'id': 'fixture', 'content': 'fixture', 'source': 'fixture',
                                'expected_revision': 1}, (self.store, 'correct')),
            ('source_documents', {'source_id': 'fixture'}, (self.runtime, 'resolve_source')),
            ('credential_list', {}, (self.registry, 'list')),
        ):
            for error, message in ((CredentialRegistryUnavailable, 'credential registry unavailable'),
                                   (AuthenticationError, 'unauthorized')):
                with self.subTest(tool=name, error=error), patch.object(*operation) as invoke:
                    self.registry.authenticate.reset_mock(side_effect=True)
                    self.registry.authenticate.side_effect = [SimpleNamespace(role='admin'),
                                                              error('fixture-private-detail')]
                    response = self.call(name, arguments)
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()['result']
                    self.assertTrue(result['isError'])
                    self.assertEqual(result['content'][0]['text'], f'Error executing tool {name}: {message}')
                    self.assertNotIn('fixture-private-detail', response.text)
                    self.assertEqual(self.registry.authenticate.call_count, 2)
                    invoke.assert_not_called()
