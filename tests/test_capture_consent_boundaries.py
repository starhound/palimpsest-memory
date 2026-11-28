"""Public consent boundaries using synthetic local fixtures only."""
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
from palimpsest.service import Service
from palimpsest.store import Store


class CaptureConsentBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.svc = Service(self.store)
        self.policy = dict(state='paused', denied_categories=['preference'], retention='durable', existing_history='retain', source='user:settings', expected_version=0)
        self.turn = dict(conversation_id='c', session_id='s', turn_id='t', content='remember that synthetic tea is good')

    def test_mcp_real_wrappers_and_canonical_contract(self):
        from adapters import palimpsest_mcp as mcp
        for op in ['capture_consent_inspect', 'capture_consent_set', 'capture_consent_history']:
            self.assertEqual(set(inspect.signature(getattr(mcp, 'memory_' + op)).parameters), set(REGISTRY[op].args))
        with patch.object(mcp, 'get_service', return_value=self.svc):
            result = mcp.memory_capture_consent_set(**self.policy)
            self.assertEqual(mcp.memory_capture_consent_inspect(), result)
            self.assertEqual(mcp.memory_capture_consent_history()['results'], [result])
            self.assertEqual(mcp.memory_ingest_turn(**self.turn)['reason'], 'capture_paused')

    def test_real_cli_write_read_history_and_no_scope_input(self):
        base = [sys.executable, '-m', 'palimpsest.cli', '--db', str(self.path), '--namespace', 'n', '--workspace', 'w']
        result = subprocess.run(base + ['capture-consent-set', '--state', 'revoked', '--denied-category', 'preference', '--retention', 'no_capture', '--existing-history', 'separate_erasure', '--source', 'user:cli', '--expected-version', '0'], text=True, capture_output=True, env=dict(os.environ, PYTHONPATH=os.getcwd()))
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = json.loads(result.stdout)
        for operation in ['capture-consent-inspect', 'capture-consent-history']:
            out = subprocess.run(base + [operation], text=True, capture_output=True, env=dict(os.environ, PYTHONPATH=os.getcwd()))
            self.assertEqual(out.returncode, 0, out.stderr)
            data = json.loads(out.stdout)
            self.assertEqual(data['results'] if operation.endswith('history') else data, [expected] if operation.endswith('history') else expected)
        self.assertEqual(self.store.ingest_turn(**self.turn)['reason'], 'consent_revoked')

    def test_hermes_real_handler_schema_read_only_and_no_mutation_retry(self):
        from tests.test_hermes_provider_isolation import load_provider
        provider = load_provider().PalimpsestProvider()
        schemas = {s['name']: s for s in provider.get_tool_schemas()}
        for op in ['capture_consent_inspect', 'capture_consent_set', 'capture_consent_history']:
            schema = schemas['memory_' + op]['parameters']
            self.assertEqual(set(schema['properties']), set(REGISTRY[op].args))
            self.assertEqual(set(schema.get('required', [])), set(REGISTRY[op].required))
        calls = []
        def call(name, args, **kwargs):
            calls.append((name, kwargs))
            return self.svc.dispatch(name.removeprefix('memory_'), args)
        provider._call = call
        result = json.loads(provider.handle_tool_call('memory_capture_consent_set', self.policy))
        self.assertEqual(result['state'], 'paused')
        self.assertEqual(json.loads(provider.handle_tool_call('memory_capture_consent_inspect', {})), result)
        self.assertEqual(json.loads(provider.handle_tool_call('memory_ingest_turn', self.turn))['reason'], 'capture_paused')
        provider.sync_turn(self.turn['content'], '', conversation_id='hook', session_id='hook', turn_id='hook')
        self.assertTrue(all(not opts.get('retry') for _, opts in calls))
        provider.read_only = True
        self.assertEqual(json.loads(provider.handle_tool_call('memory_capture_consent_inspect', {})), result)
        self.assertEqual(json.loads(provider.handle_tool_call('memory_capture_consent_set', self.policy))['error'], 'evaluation provider is read-only')
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_capture_consent_set', dict(self.policy, workspace='spoof'))))
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 0)

    def test_authenticated_http_policy_scope_roles_receipt_and_denial(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        first = call('ingest_turn', self.turn)[1]['result']
        code, response = call('capture_consent_set', self.policy)
        self.assertEqual(code, 200)
        expected = response['result']
        self.assertEqual(call('capture_consent_inspect', {})[1]['result'], expected)
        self.assertEqual(call('capture_consent_history', {})[1]['result']['results'], [expected])
        self.assertEqual(call('capture_consent_inspect', {}, token='synthetic-other-token')[1]['result']['version'], 0)
        self.assertEqual(call('capture_consent_set', self.policy, token='synthetic-reader-token')[0], 403)
        self.assertEqual(call('capture_consent_inspect', {}, token='unknown')[0], 401)
        self.assertEqual(call('capture_consent_set', dict(self.policy, actor='other'))[0], 400)
        self.assertEqual(call('ingest_turn', self.turn)[1]['result'], first)
        self.assertEqual(call('ingest_turn', dict(self.turn, turn_id='new'))[1]['result']['reason'], 'capture_paused')
        self.assertEqual(call('candidate_approve', {'id': first['candidate_id']})[0], 403)
        self.assertEqual(call('capture_consent_set', self.policy)[0], 409)
        with service.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 1)

    def test_source_category_cannot_be_relabeled_to_bypass_denial(self):
        first = self.svc.dispatch('ingest_turn', dict(self.turn, content='remember that I prefer synthetic tea'))
        self.svc.dispatch('capture_consent_set', dict(self.policy, state='active'))
        with self.assertRaisesRegex(PermissionError, 'category_denied'):
            self.svc.dispatch('candidate_enqueue', dict(content='synthetic relabeled', source='test', category='general', source_turn_id=first['source_turn_id']))
        with self.assertRaisesRegex(PermissionError, 'category_denied'):
            self.svc.dispatch('candidate_approve', dict(id=first['candidate_id'], category='general'))


if __name__ == '__main__':
    unittest.main()
