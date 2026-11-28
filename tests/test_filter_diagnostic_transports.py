"""Issue 25 public surfaces, synthetic credentials and disposable databases."""
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import REGISTRY
from palimpsest.security import Principal
from palimpsest.service import Service
from palimpsest.store import Store


class FilterDiagnosticTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.service = Service(self.store, require_principal=True)
        self.admin = Principal('p', 'owner', 'deploy', 'w', 'admin', 'c')
        self.store.remember('SECRET_TRANSPORT_MARKER', 'SECRET_SOURCE_MARKER', category='secret')

    def test_mcp_contract_and_fail_closed_without_server_principal(self):
        from adapters import palimpsest_mcp as mcp
        spec = REGISTRY['retrieval_diagnostics']
        self.assertEqual(spec.permission, 'diagnostic')
        self.assertFalse(spec.mutating)
        self.assertFalse(spec.idempotent)
        self.assertEqual(set(inspect.signature(mcp.memory_retrieval_diagnostics).parameters), set(spec.args))
        with patch.object(mcp, 'get_service', return_value=Service(self.store)):
            with self.assertRaises(PermissionError):
                mcp.memory_retrieval_diagnostics()
            with self.assertRaises(TypeError):
                mcp.memory_retrieval_diagnostics(trusted_local=True)
        # A server-authenticated context, not a tool argument, supplies authority.
        class BoundService:
            def dispatch(_, operation, args):
                return self.service.dispatch(operation, args, principal=self.admin)
        with patch.object(mcp, 'get_service', return_value=BoundService()):
            result = mcp.memory_retrieval_diagnostics()
        self.assertNotIn('SECRET_', json.dumps(result))
        self.assertEqual(result['stages']['category']['rejected'], 1)

    def test_real_cli_explicit_local_trust_audit_only_and_missing_db(self):
        command = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.path),
                   '--namespace', 'n', '--workspace', 'w', 'retrieval-diagnostics']
        denied = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(denied.returncode, 0)
        self.assertNotIn('SECRET_', denied.stderr + denied.stdout)
        with self.store._connection() as db:
            db.execute("UPDATE memories SET provenance_status='legacy',provenance_complete='0'")
            before = {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table)]
                      for table in ('memories', 'memory_fts', 'requests', 'retrieval_log', 'retention')}
        run = subprocess.run(command + ['--trusted-local-diagnostics'], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertNotIn('SECRET_', run.stdout)
        self.assertEqual(result['scoped_scanned'], 1)
        with self.store._connection() as db:
            for table, rows in before.items():
                self.assertEqual(rows, [tuple(row) for row in db.execute('SELECT * FROM ' + table)])
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual([event['outcome'] for event in events], ['ok', 'denied'])
        self.assertTrue(all(event['principal'] == 'trusted-local' for event in events))
        for extra in (['--include-content'], ['--principal', 'spoof']):
            self.assertNotEqual(subprocess.run(command + extra, capture_output=True).returncode, 0)
        absent = Path(self.tmp.name) / 'absent.db'
        # Reconstruct explicitly to avoid CLI positional assumptions.
        run = subprocess.run([sys.executable, '-m', 'palimpsest.cli', '--db', str(absent),
                              'retrieval-diagnostics', '--trusted-local-diagnostics'], capture_output=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse(absent.exists())

    def test_authenticated_http_roles_scope_counts_secrets_and_revocation(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        store = service.store
        store.remember('SECRET_HTTP_MARKER', 'SECRET_SOURCE_MARKER', category='secret')
        status, payload = call('retrieval_diagnostics', {})
        self.assertEqual(status, 200)
        before = payload
        store.remember('SECRET_OTHER_MARKER', 'test', visibility='private',
                       owner_agent='other', owner_deployment='deploy')
        self.assertEqual(call('retrieval_diagnostics', {}), (200, before))
        for token in ('synthetic-other-token', 'synthetic-reader-token'):
            status, payload = call('retrieval_diagnostics', {}, token=token)
            self.assertEqual(status, 403)
            self.assertNotIn('scoped_scanned', json.dumps(payload))
        self.assertEqual(call('retrieval_diagnostics', {}, token='unknown')[0], 401)
        for key in ('workspace', 'principal', 'namespace', 'agent', 'deployment'):
            self.assertEqual(call('retrieval_diagnostics', {key: 'spoof'})[0], 403)
        for key in ('id', 'category', 'include_content', 'trusted_local'):
            status, payload = call('retrieval_diagnostics', {key: 'SECRET_INPUT_MARKER'})
            self.assertEqual(status, 400)
            self.assertNotIn('SECRET_', json.dumps(payload))
        self.assertNotIn('SECRET_', json.dumps(store.audit_list(operation='retrieval_diagnostics')))
        owner = service.security.authenticate('synthetic-owner-token')
        service.security.revoke(owner.credential_id, actor=owner)
        self.assertEqual(call('retrieval_diagnostics', {})[0], 401)

    def test_hermes_schema_no_retry_readonly_denial_and_server_authorization(self):
        from tests.test_hermes_provider_isolation import load_provider
        provider = load_provider().PalimpsestProvider()
        schemas = {schema['name']: schema for schema in provider.get_tool_schemas()}
        self.assertEqual(set(schemas['memory_retrieval_diagnostics']['parameters']['properties']),
                         set(REGISTRY['retrieval_diagnostics'].args))
        calls = []
        def call(name, args, **kwargs):
            calls.append(kwargs)
            return self.service.dispatch('retrieval_diagnostics', args, principal=self.admin)
        with patch.object(provider, '_call', side_effect=call):
            result = json.loads(provider.handle_tool_call('memory_retrieval_diagnostics', {}))
            self.assertEqual(result['scoped_scanned'], 1)
            self.assertFalse(calls[0]['retry'])
            for key in ('workspace', 'principal', 'agent', 'deployment', 'namespace'):
                self.assertIn('error', json.loads(provider.handle_tool_call('memory_retrieval_diagnostics', {key: 'spoof'})))
            self.assertEqual(len(calls), 1)
            provider.read_only = True
            self.assertEqual(json.loads(provider.handle_tool_call('memory_retrieval_diagnostics', {}))['error'],
                             'evaluation provider is read-only')
            self.assertEqual(len(calls), 1)
        provider.read_only = False
        with patch.object(provider, '_call', side_effect=lambda name, args, **kw: Service(self.store).dispatch('retrieval_diagnostics', args)):
            denied = provider.handle_tool_call('memory_retrieval_diagnostics', {})
            self.assertIn('error', json.loads(denied))
            self.assertNotIn('SECRET_', denied)


    def test_actual_mcp_registry_enforces_capability_and_serializes_counts_only(self):
        import asyncio
        from adapters import palimpsest_mcp as mcp
        from tests.test_search_pagination_transports import _payload

        async def exercise_authorized():
            tools = {tool.name: tool for tool in await mcp.mcp.list_tools()}
            schema = tools['memory_retrieval_diagnostics'].inputSchema
            self.assertEqual(set(schema['properties']), set(REGISTRY['retrieval_diagnostics'].args))
            result = _payload(await mcp.mcp.call_tool('memory_retrieval_diagnostics', {}))
            self.assertEqual(result['stages']['category']['rejected'], 1)
            self.assertNotIn('SECRET_', json.dumps(result))
        class BoundService:
            def dispatch(_, operation, args):
                return self.service.dispatch(operation, args, principal=self.admin)
        with patch.object(mcp, '_service', BoundService()):
            asyncio.run(exercise_authorized())

        async def exercise_denied():
            with self.assertRaises(Exception):
                await mcp.mcp.call_tool('memory_retrieval_diagnostics', {})
        with patch.object(mcp, '_service', Service(self.store)):
            asyncio.run(exercise_denied())
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual([event['outcome'] for event in events], ['denied', 'ok'])


if __name__ == '__main__':
    unittest.main()
