"""Exercise the shipped HTTP CLI with a local journal and synthetic authority only."""
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_document_checkpoint import GitSyncCheckpoint, _Journal
from adapters.opensearch_document_runtime import OpenSearchDocumentRuntime
from adapters.palimpsest_mcp_http import main
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.security import AuthenticationError
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_document_runtime import ACTOR, REF, SCOPE, SOURCE, SyntheticBackend


class DocumentHistoryMCPTests(unittest.TestCase):
    tool = 'source_sync_history'

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix='document-history-mcp-'))
        root = Path(temp)
        repo = root / 'repo'
        (repo / '.git').mkdir(parents=True)
        self.state = root / 'state'
        self.state.mkdir(mode=0o700)
        self.config_path = root / 'documents.json'
        self.config = {
            'repositories': {'approved': str(repo)}, 'sync_state_dir': str(self.state),
            'sources': [{'source_id': SOURCE, 'alias': 'approved', 'ref': REF, 'index': 'fixture-documents',
                         'principal': {key: getattr(ACTOR, key)
                                       for key in ('principal_id', 'agent', 'deployment', 'workspace')}}],
        }
        self.backend = SyntheticBackend()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), *SCOPE)
        runtime = OpenSearchDocumentRuntime(self.backend, *SCOPE, self.config)
        runtime.initialize()
        with runtime._locked_sync_journal(ACTOR, SOURCE, checkpoint_history=True) as (_, journal, binding):
            self.completed = [
                {'binding': binding, 'base': None, 'target': 'f' * 40, 'plan': '1' * 64},
                {'binding': binding, 'base': 'f' * 40, 'target': 'a' * 40, 'plan': '2' * 64},
            ]
            for receipt in self.completed:
                journal.save(GitSyncCheckpoint(phase='pending', **receipt))
                journal.save(GitSyncCheckpoint(phase='confirmed', **receipt))
            journal.save(GitSyncCheckpoint(binding, 'a' * 40, 'b' * 40, '3' * 64, 'pending'))
        self.slot, = self.state.glob('*.json')
        self.lock, = self.state.glob('*.lock')
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')))
        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')))
        self.enterContext(patch.object(_Journal, 'save', side_effect=AssertionError('unexpected journal write')))

    def cli_app(self, **options):
        self.config_path.write_text(json.dumps({**self.config, **options}), encoding='utf-8')
        self.config_path.chmod(0o600)
        command = ['palimpsest-mcp-http', '--storage-backend', 'opensearch', '--namespace', SCOPE[0],
                   '--workspace', SCOPE[1], '--authority-document-config', str(self.config_path),
                   '--credential-registry-index', 'fixture-credentials']

        class Registry:
            namespace, workspace = SCOPE
            backend = SimpleNamespace(index='fixture-credentials')

            def verify(self):
                pass

            def authenticate(self, token, *, workspace):
                if workspace != SCOPE[1] or token not in ('writer', 'ungranted', 'reader'):
                    raise AuthenticationError('unauthorized')
                if token == 'ungranted':
                    return replace(ACTOR, principal_id='different-principal-id')
                return replace(ACTOR, role='agent') if token == 'reader' else ACTOR

        with (patch.object(sys, 'argv', command), patch.dict(os.environ, {}, clear=True),
              patch.object(OpenSearchAuthority, 'from_environment', return_value=self.store),
              patch.object(self.store, 'verify'),
              patch('adapters.palimpsest_mcp_http._credential_registry', return_value=Registry()),
              patch('uvicorn.run') as serve):
            main()
        serve.assert_called_once()
        self.backend.calls.clear()
        return TestClient(serve.call_args.args[0], base_url='http://127.0.0.1:15301',
                          client=('127.0.0.1', 45100))

    def rpc(self, client, method, token='writer', **params):
        response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                               'Authorization': f'Bearer {token}'},
                               json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        self.assertEqual(response.status_code, 200)
        return response.json()['result']

    def tools(self, client):
        return {tool['name']: tool for tool in self.rpc(client, 'tools/list')['tools']}

    def call(self, client, token='writer', **arguments):
        return self.rpc(client, 'tools/call', token, name=self.tool, arguments={'source_id': SOURCE, **arguments})

    def test_cli_opt_in_returns_exact_confirmed_receipts_in_persisted_order(self):
        with self.cli_app() as client:
            defaults = self.tools(client)
        before = self.slot.read_bytes()
        lock_inode = self.lock.stat().st_ino
        with self.cli_app(expose_sync_history=True) as client:
            tools = self.tools(client)
            history = tools.pop(self.tool)
            self.assertIs(history['annotations']['readOnlyHint'], True)
            schema = history['inputSchema']
            self.assertEqual(tools, defaults)
            self.assertEqual(set(schema['properties']), {'source_id'})
            self.assertEqual(schema['required'], ['source_id'])
            self.assertIs(schema['additionalProperties'], False)
            response = self.call(client)
            self.assertFalse(response.get('isError', False), response)
            self.assertEqual(response['structuredContent'], {'source_id': SOURCE, 'completed': self.completed})
        self.assertEqual(self.slot.read_bytes(), before)
        self.assertEqual(self.lock.stat().st_ino, lock_inode)
        self.assertTrue(self.backend.calls)
        self.assertTrue(all(method == 'GET' and path in ('/', '') for _, method, path, _ in self.backend.calls))

    def test_cli_denies_same_scope_ungranted_writer_before_index_or_journal_access(self):
        with (self.cli_app(expose_sync_history=True) as client,
              patch('adapters.opensearch_document_runtime.maintain_git_sync') as journal):
            self.assertIn(self.tool, self.tools(client))
            for token, arguments in (('ungranted', {}), ('reader', {}), ('writer', {'source_id': 'unknown'}),
                                     ('writer', {'path': str(self.slot)})):
                with self.subTest(token=token, arguments=arguments):
                    response = self.call(client, token, **arguments)
                    self.assertTrue(response['isError'])
                    self.assertNotIn('structuredContent', response)
            journal.assert_not_called()
            self.assertEqual(self.backend.calls, [])

    def test_cli_does_not_register_history_when_disabled(self):
        for options in ({}, {'expose_sync_history': False}):
            with (self.subTest(options=options), self.cli_app(**options) as client,
                  patch.object(OpenSearchDocumentRuntime, 'read_sync_history') as reader):
                self.assertNotIn(self.tool, self.tools(client))
                self.assertTrue(self.call(client)['isError'])
                reader.assert_not_called()
                self.assertEqual(self.backend.calls, [])

    def test_cli_rejects_nonmatching_binding_or_unavailable_maintainer_lock(self):
        import fcntl

        with self.cli_app(expose_sync_history=True) as client:
            before = self.slot.read_bytes()
            envelope = json.loads(before)
            envelope['completed'][0]['binding'] = '0' * 64
            self.slot.write_text(json.dumps(envelope), encoding='utf-8')
            response = self.call(client)
            self.assertTrue(response['isError'])
            self.assertNotIn('structuredContent', response)
            self.slot.write_bytes(before)
            with patch.object(_Journal, 'completed_history') as read:
                with self.lock.open('rb') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.assertTrue(self.call(client)['isError'])
                self.lock.unlink()
                response = self.call(client)
                self.assertTrue(response['isError'])
                self.assertNotIn('structuredContent', response)
                read.assert_not_called()
            self.assertFalse(self.lock.exists())
            self.assertEqual(self.slot.read_bytes(), before)

    def test_opt_in_requires_boolean_and_state_directory(self):
        for options in ({'expose_sync_history': 'true'}, {'expose_sync_history': True}):
            config = {**self.config, **options}
            if options['expose_sync_history'] is True:
                del config['sync_state_dir']
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, 'expose_sync_history'):
                OpenSearchDocumentRuntime(self.backend, *SCOPE, config)
