"""Issue 18 public adapters exercise the real core on disposable synthetic DBs."""
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts.operations import REGISTRY, ContractPermissionError
from palimpsest.service import Service
from palimpsest.store import Store



class ExplicitCorrectionTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='n', workspace='w')
        self.svc = Service(self.store)
        self.parent = self.remember('synthetic tea')
        self.receipt = self.store.ingest_turn('c', 's', 't', 'correct memory "synthetic tea" to "synthetic coffee"')
        self.args = dict(source_turn_id=self.receipt['source_turn_id'])

    def remember(self, content):
        """A user-confirmed synthetic target; transports never widen eligibility."""
        row = self.store.remember(content, 'manual')
        repaired = self.store.provenance_repair(row['id'], user_confirmed=True)
        self.assertTrue(repaired['repair_applied'], repaired)
        self.assertEqual(repaired['classification'], 'verified')
        return row

    def snapshot(self):
        with self.store._connection() as db:
            return '\n'.join(db.iterdump())

    def test_mcp_real_wrapper_schema_review_confirm_and_replay(self):
        from adapters import palimpsest_mcp as mcp
        self.assertEqual(set(inspect.signature(mcp.memory_correction_request).parameters), set(REGISTRY['correction_request'].args))
        with patch.object(mcp, 'get_service', return_value=self.svc):
            before = self.snapshot()
            preview = mcp.memory_correction_request(**self.args)
            self.assertEqual(preview, self.svc.dispatch('correction_request', self.args))
            self.assertEqual(self.snapshot(), before)
            args = dict(self.args, target_id=preview['target_id'], review_hash=preview['review_hash'], confirmed=True, request_id='mcp-key')
            first = mcp.memory_correction_request(**args)
            self.assertEqual(mcp.memory_correction_request(**args), first)
            with self.assertRaises(TypeError):
                mcp.memory_correction_request(**self.args, workspace='spoof')
        self.svc.require_principal = True
        with patch.object(mcp, 'get_service', return_value=self.svc):
            with self.assertRaises(ContractPermissionError):
                mcp.memory_correction_request(**self.args)

    def test_hermes_real_handler_schema_and_no_automatic_retry_or_hook_apply(self):
        from tests.test_hermes_provider_isolation import load_provider
        provider = load_provider().PalimpsestProvider()
        schema = {s['name']: s for s in provider.get_tool_schemas()}['memory_correction_request']['parameters']
        self.assertEqual(set(schema['properties']), set(REGISTRY['correction_request'].args))
        self.assertEqual(set(schema['required']), set(REGISTRY['correction_request'].required))
        calls = []
        def call(name, args, **kwargs):
            calls.append((name, args, kwargs))
            self.assertEqual(name, 'memory_correction_request')
            return self.svc.dispatch('correction_request', args)
        provider._call = call
        preview = json.loads(provider.handle_tool_call('memory_correction_request', self.args))
        args = dict(self.args, target_id=preview['target_id'], review_hash=preview['review_hash'], confirmed=True, request_id='hermes-key')
        first = json.loads(provider.handle_tool_call('memory_correction_request', args))
        self.assertEqual(json.loads(provider.handle_tool_call('memory_correction_request', args)), first)
        self.assertTrue(all(not opts['retry'] for _, _, opts in calls))
        count = len(calls)
        provider.sync_turn('correct memory "synthetic tea" to "coffee"', '', session_id='no-auto-apply')
        self.assertEqual(len(calls), count)
        provider.read_only = True
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_correction_request', args)))
        provider.read_only = False
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_correction_request', dict(args, workspace='spoof'))))
        self.assertEqual(len(calls), count)

    def cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'palimpsest.cli', '--db', str(self.path), '--namespace', 'n', '--workspace', 'w', 'correction-request', self.receipt['source_turn_id'], *args], capture_output=True, text=True, timeout=15, env=dict(os.environ, PYTHONPATH=str(Path.cwd())))

    def test_cli_actual_process_preview_confirm_replay_and_no_startup_backfill(self):
        before = self.snapshot()
        response = self.cli()
        self.assertEqual(response.returncode, 0, response.stderr)
        preview = json.loads(response.stdout)
        self.assertEqual(preview, self.svc.dispatch('correction_request', self.args))
        self.assertEqual(self.snapshot(), before)
        args = ['--target-id', preview['target_id'], '--review-hash', preview['review_hash'], '--confirmed', '--request-id', 'cli-key']
        response = self.cli(*args)
        self.assertEqual(response.returncode, 0, response.stderr)
        result = json.loads(response.stdout)
        self.assertEqual(result['status'], 'corrected')
        before = self.snapshot()
        self.assertEqual(json.loads(self.cli(*args).stdout), result)
        self.assertEqual(self.snapshot(), before)

    def test_cli_ambiguous_confirmed_and_missing_db_never_write(self):
        self.remember('synthetic tea')
        before = self.snapshot()
        response = self.cli('--confirmed', '--request-id', 'no-write')
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout)['status'], 'needs_target')
        self.assertEqual(self.snapshot(), before)
        self.path = Path(self.tmp.name) / 'nonexistent.db'
        response = self.cli('--confirmed')
        self.assertNotEqual(response.returncode, 0)
        self.assertFalse(self.path.exists())

    def test_http_real_authorization_ambiguity_scope_review_and_replay(self):
        from tests.test_source_turn_transports import SourceTurnTransportTests
        harness = SourceTurnTransportTests('test_http_cross_principal_isolation_role_and_session')
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        call, service = harness.http_server()
        parent = call('remember', dict(content='synthetic tea', source='manual', visibility='private'))[1]['result']
        status, repaired = call('provenance_repair', dict(id=parent['id'], user_confirmed=True))
        self.assertEqual((status, repaired['result']['classification']), (200, 'verified'), repaired)
        receipt = call('ingest_turn', dict(harness.args, content='correct memory "synthetic tea" to "synthetic coffee"'))[1]['result']
        args = dict(source_turn_id=receipt['source_turn_id'])
        self.assertEqual(call('correction_request', args, token='unknown')[0], 401)
        self.assertEqual(call('correction_request', args, token='synthetic-reader-token')[0], 403)
        self.assertEqual(call('correction_request', args, token='synthetic-other-token')[0], 403)
        for field in ['workspace', 'namespace', 'principal', 'source', 'content', 'agent', 'deployment', 'visibility']:
            self.assertIn(call('correction_request', dict(args, **{field: 'spoof'}))[0], (400, 403))
        def snapshot():
            with service.store._connection() as db:
                return '\n'.join(db.iterdump())
        before = snapshot()
        preview = call('correction_request', args)[1]['result']
        self.assertEqual(preview['target_id'], parent['id'])
        self.assertEqual(snapshot(), before)
        args.update(target_id=preview['target_id'], review_hash=preview['review_hash'], confirmed=True, request_id='http-correction')
        first = call('correction_request', args)
        self.assertEqual(first[0], 200)
        before = snapshot()
        self.assertEqual(call('correction_request', args), first)
        self.assertEqual(call('correction_request', args, token='synthetic-other-token')[0], 403)
        self.assertEqual(snapshot(), before)
        receipt = call('ingest_turn', dict(harness.args, turn_id='missing', content='correct memory "missing" to "coffee"'))[1]['result']
        before = snapshot()
        result = call('correction_request', dict(source_turn_id=receipt['source_turn_id'], confirmed=True, request_id='missing'))
        self.assertEqual(result[1]['result']['status'], 'needs_target')
        self.assertEqual(snapshot(), before)


if __name__ == '__main__':
    unittest.main()
