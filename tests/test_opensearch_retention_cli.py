"""Operator receipt routing against the native retention fixture, without sockets."""
import copy
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.response import addinfourl

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest import cli
from palimpsest.opensearch_authority import OpenSearchAuthority, WriteConflict, _digest
from palimpsest.opensearch_service import AuthorityPrincipal, OpenSearchService
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_retention_receipt import ReceiptFixture

_SCOPE = ('synthetic', 'receipts')
_ENDPOINT = 'http://127.0.0.1:8000/mcp'  # Used only to construct a request, never opened.
_READ_ENV = 'PALIMPSEST_OPENSEARCH_AUTHORITY_READ_TOKEN'
_READ_TOKEN = 'r' * 32
_REQUEST_ID = ' Synthetic receipt / \u03b1 '
_EXPIRY = '2026-01-01T00:00:00Z'
_CREATED_AT = '2025-12-01T00:00:00Z'
_SEARCH = ('POST', '/_search?allow_partial_search_results=false')
_MGET = ('POST', '/_mget?realtime=true&_source_includes=namespace,workspace,state,revision,expires_at,'
         'retention_request_id,retention_receipt')


def invoke_cli(*args):
    stdout, stderr = io.StringIO(), io.StringIO()
    with (patch.object(sys, 'argv', ['palimpsest-cli', *args]),
          redirect_stdout(stdout), redirect_stderr(stderr)):
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code, stdout.getvalue(), stderr.getvalue()
    return 0, stdout.getvalue(), stderr.getvalue()


class FixtureResponse(io.BytesIO):
    status = 200

    def __init__(self, envelope):
        super().__init__(json.dumps(envelope).encode())
        self.headers = Message()
        self.headers['Content-Type'] = 'application/json'


class RetentionReceiptCLITests(unittest.TestCase):
    def setUp(self):
        self.backend = ReceiptFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), *_SCOPE)
        self.store.initialize()
        self.service = OpenSearchService(self.store)
        self.principal = AuthorityPrincipal(*_SCOPE, 'read')
        self.ident = self.seed_record('applied')
        self.applied_args = self.execute_args()
        with patch('palimpsest.opensearch_authority._now', return_value=_EXPIRY):
            self.store.retention_execute(*self.applied_args, True, _REQUEST_ID)
        self.calls = []

    def seed_record(self, suffix):
        with patch('palimpsest.opensearch_authority._now', return_value=_CREATED_AT):
            ident = self.store.remember('Synthetic retained payload ' + suffix, 'fixture',
                                        request_id='create-' + suffix)['id']
            self.store.set_retention(ident, _EXPIRY, expected_revision=1)
        return ident

    def execute_args(self):
        preview = self.store.retention_preview(_EXPIRY)
        return preview['now'], preview['policy_version'], preview['preview_hash']

    def run_cli(self, request_id=_REQUEST_ID, *, workspace=_SCOPE[1], env=None,
                endpoint=_ENDPOINT, result_overrides=None, role='read', operation='retention-receipt',
                transport=None):
        server_stderr = sys.stderr

        def open_fixture(request, *, timeout):
            self.assertEqual(request.full_url, _ENDPOINT)
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + _READ_TOKEN)
            payload = json.loads(request.data)
            self.assertEqual(payload['method'], 'tools/call')
            params = payload['params']
            self.calls.append((params['name'], params['arguments']))
            if transport is not None:
                # Adapt the real ASGI response to urllib without changing the MCP envelope.
                # Keep in-process server logs out of the client-only stderr capture.
                with redirect_stderr(server_stderr):
                    response = transport.request(request.get_method(), request.full_url,
                                                 headers=dict(request.header_items()), content=request.data)
                headers = Message()
                headers['Content-Type'] = response.headers['content-type']
                return addinfourl(io.BytesIO(response.content), headers, response.url, response.status_code)
            result = self.service.dispatch(params['name'], params['arguments'], self.principal)
            if params['name'] == 'memory_health':
                result['credential_role'] = role
            elif result_overrides:
                result.update(result_overrides)
            return FixtureResponse({'jsonrpc': '2.0', 'id': payload['id'],
                                    'result': {'structuredContent': result}})

        argv = ['--namespace', _SCOPE[0], '--workspace', workspace,
                operation, '--authority-endpoint', endpoint, '--request-id', request_id]
        if operation == 'retention-execute':
            argv += ['--now', _EXPIRY, '--policy-version', 'opensearch-retention-v1',
                     '--preview-hash', 'a' * 64, '--confirmed']
        with (patch.dict(os.environ, {_READ_ENV: _READ_TOKEN} if env is None else env, clear=True),
              patch('palimpsest.authority_client.build_opener') as opener,
              patch.object(cli.Service, 'open_database', side_effect=AssertionError('must not open SQLite')),
              patch('sqlite3.connect', side_effect=AssertionError('must not open SQLite'))):
            opener.return_value.open.side_effect = open_fixture
            return invoke_cli(*argv)

    def assert_mcp_receipt(self, request_id, status, ids=(), *, expected=None, digest=None):
        app = create_authority_app(self.store, AuthorityCredentials(_READ_TOKEN, 'w' * 32, _SCOPE[1]))
        before = copy.deepcopy(self.backend.documents)
        with (TestClient(app, client=('127.0.0.1', 12345), follow_redirects=False) as transport,
              patch.object(self.backend, '_request', wraps=self.backend._request) as request):
            code, output, error = self.run_cli(request_id, transport=transport)
        self.assertEqual((code, error), (0, ''))
        self.assertEqual(json.loads(output), {
            'contract_version': 'opensearch-retention-v1',
            'scope': {'namespace': _SCOPE[0], 'workspace': _SCOPE[1]},
            'request_id': request_id,
            'status': status,
            'counts': {'tombstoned': len(ids), 'expected': expected},
            'receipt_digest': digest,
            'receipts': [{'id': ident, 'revision': 3, 'expires_at': _EXPIRY} for ident in ids],
        })
        self.assertNotIn('Synthetic retained payload', output)
        self.assertNotIn(_READ_TOKEN, output)
        self.assertEqual(self.calls, [('memory_health', {}),
                                      ('memory_retention_receipt', {'request_id': request_id})])
        self.assertEqual([c.args[:2] for c in request.call_args_list if c.args[0] != 'GET'],
                         [_SEARCH, _MGET] if ids else [_SEARCH])
        self.assertEqual(self.backend.documents, before)

    def test_cli_to_shipped_mcp_reads_applied_receipt_without_writes(self):
        self.assert_mcp_receipt(_REQUEST_ID, 'applied', (self.ident,),
                                expected=1, digest=_digest(*self.applied_args))

    def test_cli_to_shipped_mcp_reads_partial_receipt_after_interrupted_execute(self):
        ids = {self.seed_record('partial-1'), self.seed_record('partial-2')}
        args = self.execute_args()
        request_id = ' Synthetic partial receipt / \u03b1 '
        committed = []
        write = self.store._write

        def interrupt_after_first(ident, row, previous):
            if committed:
                raise WriteConflict('synthetic CAS conflict')
            write(ident, row, previous)
            committed.append(ident)

        with (patch.object(self.store, '_write', side_effect=interrupt_after_first),
              patch('palimpsest.opensearch_authority._now', return_value=_EXPIRY),
              self.assertRaisesRegex(ValueError, 'preview changed')):
            self.store.retention_execute(*args, True, request_id)
        (survivor,) = ids - set(committed)
        self.assertEqual(self.backend.documents[survivor]['_source']['state'], 'active')
        self.assert_mcp_receipt(request_id, 'partial', committed, expected=2, digest=_digest(*args))

    def test_cli_to_shipped_mcp_reads_not_found_without_normalizing_id(self):
        self.assert_mcp_receipt(_REQUEST_ID.strip(), 'not_found')

    def test_refuses_wrong_scope_or_role_before_receipt_call(self):
        for options in ({'workspace': 'other'}, {'role': 'write'}):
            with self.subTest(options=options):
                self.calls.clear()
                code, output, _ = self.run_cli(**options)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, '')
                self.assertEqual(self.calls, [('memory_health', {})])

    def test_refuses_unbound_receipt_without_printing_it(self):
        for overrides in ({'scope': {'namespace': _SCOPE[0], 'workspace': 'other'}},
                          {'request_id': 'other'}):
            with self.subTest(overrides=overrides):
                self.calls.clear()
                code, output, error = self.run_cli(result_overrides=overrides)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, '')
                self.assertNotIn(_READ_TOKEN, error)
                self.assertEqual(self.calls, [('memory_health', {}),
                                              ('memory_retention_receipt', {'request_id': _REQUEST_ID})])

    def test_refuses_malformed_or_excess_receipt_fields_without_printing(self):
        receipt = {'id': self.ident, 'revision': 3, 'expires_at': _EXPIRY}
        for overrides in (
            {'content': 'unexpected'},
            {'receipts': [{**receipt, 'content': 'unexpected'}]},
            {'receipts': [{**receipt, 'revision': True}]},
            {'receipts': [{**receipt, 'expires_at': '2026-99-01T00:00:00Z'}]},
            {'counts': {'tombstoned': True, 'expected': 1}},
            {'counts': {'tombstoned': 1, 'expected': 2}},
            {'receipt_digest': 'g' * 64},
            {'status': 'not_found'},
        ):
            with self.subTest(overrides=overrides):
                code, output, _ = self.run_cli(result_overrides=overrides)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, '')

    def test_never_falls_back_to_write_token_or_accepts_remote_endpoint(self):
        for env, endpoint in (({'PALIMPSEST_OPENSEARCH_AUTHORITY_WRITE_TOKEN': 'w' * 32}, _ENDPOINT),
                              (None, 'http://192.0.2.1:8000/mcp')):
            with self.subTest(endpoint=endpoint):
                code, output, _ = self.run_cli(env=env, endpoint=endpoint)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, '')
                self.assertEqual(self.calls, [])

    def test_authority_option_is_not_available_for_execute(self):
        code, output, _ = self.run_cli(operation='retention-execute')
        self.assertNotEqual(code, 0)
        self.assertEqual(output, '')
        self.assertEqual(self.calls, [])


class SQLiteRetentionReceiptCLITests(unittest.TestCase):
    def test_no_authority_flag_preserves_exact_sqlite_receipt(self):
        with TemporaryDirectory() as temp:
            db = Path(temp) / 'memory.db'
            scope = ('--db', str(db), '--namespace', _SCOPE[0], '--workspace', _SCOPE[1])
            env = {'HOME': temp, 'PALIMPSEST_EMBEDDING_ENABLED': '0',
                   'PALIMPSEST_LANGFUSE_ENABLED': '0', _READ_ENV: _READ_TOKEN}
            with (patch.dict(os.environ, env, clear=True),
                  patch('palimpsest.authority_client.build_opener',
                        side_effect=AssertionError('no authority transport without the flag'))):
                code, output, error = invoke_cli(*scope, 'retention-preview', '--now', _EXPIRY)
                self.assertEqual((code, error), (0, ''))
                preview = json.loads(output)
                code, output, error = invoke_cli(
                    *scope, 'retention-execute', '--now', _EXPIRY, '--policy-version', preview['policy_version'],
                    '--preview-hash', preview['preview_hash'], '--confirmed', '--request-id', _REQUEST_ID,
                )
                self.assertEqual((code, error), (0, ''))
                executed = json.loads(output)
                code, output, error = invoke_cli(*scope, 'retention-receipt', '--request-id', _REQUEST_ID)
                self.assertEqual((code, error), (0, ''))
                self.assertEqual(json.loads(output), {
                    'receipt': executed,
                    'valid': True,
                    'anchored': False,
                    'verification_scope': 'local_audit_chain; retain signed audit checkpoint externally for '
                                          'adversarial rewrite detection',
                })
