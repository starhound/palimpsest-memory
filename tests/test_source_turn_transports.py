"""Public #12 parity using synthetic disposable data, never a live gateway."""
import inspect
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts.operations import IdempotencyConflict, REGISTRY
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store


class SourceTurnTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'synthetic.db'
        self.store = Store(self.path, namespace='source-http', workspace='w')
        self.svc = Service(self.store)
        self.args = dict(conversation_id='synthetic-c', session_id='s', turn_id='t',
                         content='remember that synthetic tea is preferred')

    def test_mcp_wrapper_contract_original_receipt_defaults_and_conflicts(self):
        from adapters import palimpsest_mcp as mcp
        self.assertEqual(set(inspect.signature(mcp.memory_ingest_turn).parameters), set(REGISTRY['ingest_turn'].args))
        with patch.object(mcp, 'get_service', return_value=self.svc):
            result = mcp.memory_ingest_turn(**self.args)
            self.assertEqual(self.svc.dispatch('ingest_turn', self.args), result)
            mcp.semantic_candidate_reject(result['candidate_id'])
            self.assertEqual(mcp.memory_ingest_turn(**self.args, request_id='mcp-key'), result)
            with self.assertRaises(IdempotencyConflict):
                mcp.memory_ingest_turn(**dict(self.args, content='changed synthetic text'))
            with self.assertRaises(ValueError):
                mcp.memory_ingest_turn(**dict(self.args, turn_id='bad\nidentifier'))
            self.assertEqual(self.store.list_facts(), [])

    def test_hermes_real_handler_schema_and_sync_hook_reach_canonical_core(self):
        from tests.test_hermes_provider_isolation import load_provider
        provider = load_provider().PalimpsestProvider()
        schemas = {s['name']: s for s in provider.get_tool_schemas()}
        schema = schemas['memory_ingest_turn']['parameters']
        self.assertEqual(set(schema['properties']), set(REGISTRY['ingest_turn'].args))
        self.assertEqual(set(schema['required']), set(REGISTRY['ingest_turn'].required))
        principal = Identity('hermes-test', 'synthetic', 'w')
        calls = []
        def call(name, args, **kwargs):
            calls.append((name, args, kwargs))
            self.assertEqual(name, 'memory_ingest_turn')
            return self.svc.dispatch('ingest_turn', args, principal=principal)
        provider._call = call
        args = dict(self.args, observed_at='2026-01-01T00:00:00Z', extractor_version='explicit-v1', retention='durable', request_id='hermes-key')
        first = json.loads(provider.handle_tool_call('memory_ingest_turn', args))
        self.assertEqual(json.loads(provider.handle_tool_call('memory_ingest_turn', args)), first)
        self.assertEqual(first['evidence']['actor'], 'hermes-test:synthetic')
        # Existing Hermes error envelope is conservative, not a false success;
        # canonical HTTP/MCP preserve the typed conflict separately.
        changed = json.loads(provider.handle_tool_call('memory_ingest_turn', dict(args, content='changed synthetic text')))
        self.assertIn('error', changed)
        self.assertNotIn('source_turn_id', changed)
        malformed = json.loads(provider.handle_tool_call('memory_ingest_turn', dict(args, turn_id='bad\nturn')))
        self.assertIn('error', malformed)
        self.assertEqual(json.loads(provider.handle_tool_call('memory_ingest_turn', args)), first)
        provider.sync_turn(self.args['content'], 'synthetic ignored assistant text', conversation_id='hook', session_id='hook-session', turn_id='hook-turn')
        provider.sync_turn(self.args['content'], 'different assistant text', conversation_id='hook', session_id='hook-session', turn_id='hook-turn')
        self.assertTrue(all(not opts['retry'] for _, _, opts in calls))
        self.assertEqual(self.store.list_facts(), [])
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM source_turns').fetchone()[0], 2)
        before = len(calls)
        provider.read_only = True
        self.assertEqual(json.loads(provider.handle_tool_call('memory_ingest_turn', args))['error'], 'evaluation provider is read-only')
        provider.sync_turn(self.args['content'], '', session_id='no-write')
        self.assertEqual(len(calls), before)
        provider.read_only = False
        self.assertEqual(json.loads(provider.handle_tool_call('memory_ingest_turn', dict(args, workspace='spoof')))['error'], 'scope and endpoint are server-controlled')
        self.assertEqual(len(calls), before)

    def http_server(self):
        from adapters.global_http import serve
        # Initializes only a disposable DB with explicitly synthetic credentials.
        with patch.dict(os.environ, {'PALIMPSEST_NAMESPACE': 'source-http'}):
            server = serve(self.path, '127.0.0.1', 0, 'synthetic-owner-token', agent='owner', deployment='deploy', workspace='w')
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        service = server.RequestHandlerClass.service
        service.security.provision('other', 'deploy', 'w', 'read-write', token='synthetic-other-token')
        service.security.provision('reader', 'deploy', 'w', 'agent', token='synthetic-reader-token')
        def call(op, args, token='synthetic-owner-token', headers=None):
            req = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch',
                          data=json.dumps(dict(operation=op, args=args)).encode(),
                          headers=dict({'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}, **(headers or {})))
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)
        return call, service

    def test_http_replay_conflict_metadata_secret_and_server_owned_principal(self):
        call, service = self.http_server()
        status, response = call('ingest_turn', self.args)
        self.assertEqual(status, 200)
        result = response['result']
        self.assertEqual(result['evidence']['actor'], 'owner:deploy')
        p = service.security.authenticate('synthetic-owner-token')
        self.assertEqual(service.dispatch('ingest_turn', self.args, principal=p), result)
        self.assertEqual(call('candidate_reject', {'id': result['candidate_id']})[0], 200)
        self.assertEqual(call('ingest_turn', dict(self.args, request_id='http-key'))[1]['result'], result)
        for change in ({'content': 'changed synthetic text'}, {'extractor_version': 'explicit-v2'}, {'observed_at': '2026-01-01T00:00:00Z'}):
            status, error = call('ingest_turn', dict(self.args, **change))
            self.assertEqual((status, error['error']['code']), (409, 'idempotency_conflict'))
        for change in ({'turn_id': 'bad\nturn'}, {'observed_at': '2026-02-30T00:00:00Z'}, {'retention': 'ephemeral'}):
            self.assertEqual(call('ingest_turn', dict(self.args, **change))[0], 400)
        for field in ('workspace', 'agent', 'deployment', 'principal', 'actor'):
            self.assertIn(call('ingest_turn', dict(self.args, **{field: 'spoof'}))[0], (400, 403))
        status, payload = call('ingest_turn', dict(self.args, turn_id='secret', content='remember that password=synthetic-http-secret'))
        self.assertEqual(status, 200)
        self.assertEqual(payload['result']['status'], 'rejected_secret')
        self.assertIsNone(payload['result']['candidate_id'])
        with service.store._connection() as db:
            self.assertNotIn('synthetic-http-secret', '\n'.join(db.iterdump()))
        self.assertEqual(service.store.list_facts(), [])

    def test_http_cross_principal_isolation_role_and_session(self):
        call, service = self.http_server()
        first = call('ingest_turn', dict(self.args, request_id='owner-key'))[1]['result']
        for key in (None, 'owner-key', 'other-key'):
            args = dict(self.args)
            if key:
                args['request_id'] = key
            status, payload = call('ingest_turn', args, token='synthetic-other-token')
            self.assertEqual((status, payload['error']['code']), (409, 'idempotency_conflict'))
            self.assertNotIn(first['source_turn_id'], json.dumps(payload))
        self.assertEqual(call('candidate_list', {}, token='synthetic-other-token')[1]['result']['results'], [])
        self.assertEqual(call('candidate_worker_run', {}, token='synthetic-other-token')[1]['result'], [])
        for op in ('candidate_inspect', 'candidate_approve', 'candidate_reject', 'candidate_retry'):
            self.assertEqual(call(op, {'id': first['candidate_id']}, token='synthetic-other-token')[0], 403)
        self.assertEqual(call('ingest_turn', self.args, token='synthetic-reader-token')[0], 403)
        self.assertEqual(call('ingest_turn', self.args, token='unknown-synthetic-token')[0], 401)
        self.assertEqual(call('ingest_turn', self.args, headers={'X-Palimpsest-Agent': 'other'})[0], 403)
        other_session = call('ingest_turn', dict(self.args, session_id='different-session'), token='synthetic-other-token')
        self.assertEqual(other_session[0], 200)
        self.assertNotEqual(other_session[1]['result']['source_turn_id'], first['source_turn_id'])


if __name__ == '__main__':
    unittest.main()
