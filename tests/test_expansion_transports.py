"""Actual MCP registry, authenticated HTTP and standalone Hermes transport.

The loopback MCP bridge binds a principal in Python, not network MCP auth.
"""
import asyncio
from http.server import BaseHTTPRequestHandler
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import test_query_support
from tests.test_expansion_composition import assert_v2_attribution_event
from tests.test_query_expansion import POLICY, QUERY
from tests.test_search_pagination_transports import _payload
from tests.test_temporal_expiry_parity import PalimpsestProvider, TOOLS


class ExpansionTransportTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def args(self, operation=None):
        args = {'query': QUERY, 'expansion_policy': dict(POLICY)}
        if operation == 'context_packet':
            # Content composition needs room for the complete serialized packet.
            args['budget'] = 20000
        return args

    def check(self, response, ident):
        self.assertEqual([r['id'] for r in response['results']], [ident])
        self.assertEqual(response['expansion_retrieval']['method'], 'bounded-query-expansion')
        self.assertEqual(response['expansion_retrieval']['version'], POLICY['version'])
        self.assertEqual(response['expansion_retrieval']['original_query'], QUERY)

    def test_actual_mcp_registry_and_explicit_refusals(self):
        from adapters import palimpsest_mcp as adapter
        ident = self.remember('Cedar postgresql database')['id']
        worktree = self.remember('Git working tree cleanup preserves tracked files')['id']

        async def exercise():
            tools = {t.name: t for t in await adapter.mcp.list_tools()}
            for name in ('memory_search', 'memory_search_hybrid'):
                self.assertIn('expansion_policy', tools[name].inputSchema['properties'])
                self.check(_payload(await adapter.mcp.call_tool(name, self.args())), ident)
                packed = _payload(await adapter.mcp.call_tool(name, {
                    'query': 'git worktree cleanup',
                    'expansion_policy': {'version': 'git-working-tree-v1', 'aliases': ['git-working-tree']}}))
                self.assertEqual([row['id'] for row in packed['results']], [worktree])
                self.assertEqual(packed['expansion_retrieval']['max_expansions'], 1)
                for extra in ({'relationship_policy': {}}, {'normalization_policy': {}}, {'diversity_policy': {}},
                              {'typo_policy': {}}, {'overlap_start': '2000-01-01T00:00:00Z'}):
                    with self.assertRaises(Exception):
                        await adapter.mcp.call_tool(name, dict(self.args(), **extra))
            for name, key in (('memory_retrieval_attribution', 'attributions'), ('memory_context_packet', 'items')):
                for field in ('expansion_policy', 'as_of', 'prefetch'):
                    self.assertIn(field, tools[name].inputSchema['properties'])
                response = _payload(await adapter.mcp.call_tool(name, self.args(name.removeprefix('memory_'))))
                self.assertEqual([r['id'] for r in response[key]], [ident])
            for name in ('memory_search_page', 'memory_embedding_search'):  # temporal_graph_query retired in 0.6.0
                self.assertIn('expansion_policy', tools[name].inputSchema['properties'])
                with self.assertRaises(Exception):
                    await adapter.mcp.call_tool(name, self.args())
        with patch.object(adapter, '_service', self.service):
            original = self.service.dispatch
            with patch.object(self.service, 'dispatch', lambda op, args: original(op, args, principal=self.principal)):
                asyncio.run(exercise())

    def test_hermes_schema_forwarding_and_refusal(self):
        from adapters import palimpsest_mcp as adapter
        from http.server import ThreadingHTTPServer
        from types import SimpleNamespace
        from palimpsest.improvements import serialize_context_packet

        fact = self.remember('Cedar postgresql database 界面')
        requests, results = [], []

        class MCPBridge(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append(request)
                params = request['params']
                result = _payload(asyncio.run(adapter.mcp.call_tool(params['name'], params['arguments'])))
                results.append(result)
                body = json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': {
                    'content': [{'type': 'text', 'text': json.dumps(result)}]}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        scoped = SimpleNamespace(dispatch=lambda op, args:
            self.service.dispatch(op, args, principal=self.principal))
        active = patch.object(adapter, '_service', scoped)
        active.start()
        self.addCleanup(active.stop)
        server = ThreadingHTTPServer(('127.0.0.1', 0), MCPBridge)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        provider = PalimpsestProvider({'base_url': f'http://127.0.0.1:{server.server_port}/mcp'})
        # Exercise real handle_tool_call -> _call -> _rpc -> HTTP -> FastMCP
        # -> Service/SQLite, not a replacement provider call implementation.
        self.check(json.loads(provider.handle_tool_call('memory_search_hybrid', self.args())), fact['id'])
        schema = next(t for t in TOOLS if t['name'] == 'memory_search_hybrid')['parameters']['properties']['expansion_policy']
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(set(schema['required']), {'version', 'aliases'})
        self.assertEqual(schema['properties']['candidate_limit']['maximum'], 64)
        self.assertEqual(schema['properties']['aliases']['items']['enum'],
                         ['postgres-engine', 'workflow-next-action', 'git-working-tree'])
        self.assertEqual(schema['properties']['version']['enum'],
                         ['query-expansion-v1', 'query-expansion-v2', 'git-working-tree-v1'])
        for operation, key in (('retrieval_attribution', 'attributions'), ('context_packet', 'items')):
            name = 'memory_' + operation
            tool = next(t for t in TOOLS if t['name'] == name)
            for field in ('expansion_policy', 'as_of', 'prefetch'):
                self.assertIn(field, tool['parameters']['properties'])
            self.assertFalse(tool['annotations']['readOnlyHint'])
            selector = '2001-01-01T00:00:00Z'
            args = dict(self.args(operation), as_of='2000-12-31T19:00:00-05:00', prefetch=True,
                        negative=['replication'])
            wire = provider.handle_tool_call(name, args)
            response = json.loads(wire)
            self.assertEqual(requests[-1]['method'], 'tools/call')
            self.assertEqual(requests[-1]['params'], {'name': name, 'arguments': args})
            self.assertEqual(response['query'], QUERY)
            self.assertEqual([r['id'] for r in response[key]], [fact['id']])
            row = response[key][0]
            self.assertEqual(row['content'], fact['content'])
            self.assertEqual(row['citation']['revision_id'], fact['id'])
            self.assertEqual(row['expansion_retrieval']['original_query'], QUERY)
            self.assertEqual(row['expansion_retrieval']['rules'], {'postgres-engine': ['postgres', 'postgresql']})
            self.assertNotIn('expansion_retrieval', response)
            if operation == 'context_packet':
                self.assertEqual(tool['parameters']['properties']['budget']['default'], 2000)
                self.assertEqual(wire.encode('utf-8'), serialize_context_packet(results[-1]))
                self.assertEqual(len(wire.encode('utf-8')), response['serialized_bytes'])
                self.assertLessEqual(response['serialized_bytes'], args['budget'])
            with self.store._connection() as db:
                events = [dict(r) for r in db.execute('SELECT * FROM attribution_events')]
            self.assertEqual(len(events), 1)
            # The wire response echoes the query; the persisted row never does.
            assert_v2_attribution_event(self, events[0], QUERY, fact['id'], 'supplied', self.principal, as_of=selector)
            self.assertNotIn(QUERY, json.dumps(events))
            if operation == 'retrieval_attribution':
                self.assertEqual(row['attribution']['id'], events[0]['id'])
                self.assertEqual(row['attribution']['as_of'], selector)
            replay = json.loads(provider.handle_tool_call(name, dict(args, as_of=selector)))
            self.assertEqual([r['id'] for r in replay[key]], [fact['id']])
            with self.store._connection() as db:
                self.assertEqual([dict(r) for r in db.execute('SELECT * FROM attribution_events')], events)
            with self.store._connection(write=True) as db:
                db.execute('DELETE FROM attribution_events')
            blocked = json.loads(provider.handle_tool_call(name, dict(args, negative=['POSTGRESQL DATABASE'])))
            self.assertTrue(blocked['abstained'])
            self.assertEqual(blocked[key], [])
            self.assertNotIn('expansion_retrieval', json.dumps(blocked))
            with self.store._connection() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM attribution_events').fetchone()[0], 0)
        before = len(requests)
        for name in ('memory_search_page', 'memory_embedding_search'):
            self.assertIn('error', json.loads(provider.handle_tool_call(name, self.args())))
        self.assertEqual(len(requests), before)

    def test_authenticated_http_scope_diagnostic_visibility_and_contract(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        ident = self.remember('Cedar postgresql database')['id']
        worktree = self.remember('Git working tree cleanup preserves tracked files')['id']
        self.service.security.provision('agent', 'deploy', 'w', 'admin', token='expansion-test-token')
        handler = type('ExpansionHTTP', (APIHandler,), {'service': self.service, 'security': self.service.security})
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(op, args, token='expansion-test-token'):
            req = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch',
                          data=json.dumps({'operation': op, 'args': args}).encode(),
                          headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)
        try:
            for op in ('search', 'search_hybrid'):
                status, response = request(op, self.args())
                self.assertEqual(status, 200)
                self.check(response['result'], ident)
                for extra in ({'normalization_policy': {}}, {'typo_policy': {}}, {'relationship_policy': {}}):
                    self.assertEqual(request(op, dict(self.args(), **extra))[0], 400)
                self.assertEqual(request(op, dict(self.args(), principal='spoof'))[0], 403)
                packed = request(op, {'query': 'git worktree cleanup',
                    'expansion_policy': {'version': 'git-working-tree-v1', 'aliases': ['git-working-tree']}})
                self.assertEqual(packed[0], 200)
                self.assertEqual([row['id'] for row in packed[1]['result']['results']], [worktree])
            denied = request('search', self.args(), token='unknown')
            self.assertEqual(denied[0], 401)
            self.assertNotIn('expansion_retrieval', json.dumps(denied[1]))
            for op in ('retrieval_attribution', 'context_packet'):
                status, response = request(op, self.args(op))
                self.assertEqual(status, 200)
                key = 'items' if op == 'context_packet' else 'attributions'
                self.assertEqual([r['id'] for r in response['result'][key]], [ident])
            for op in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
                self.assertEqual(request(op, self.args())[0], 400)
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='other' WHERE id=?", (ident,))
            response = request('search', self.args())[1]['result']
            self.assertEqual(response['results'], [])
            self.assertEqual(response['expansion_retrieval']['candidates'], 0)
            actor = self.service.security.authenticate('expansion-test-token')
            self.service.security.revoke(actor.credential_id, actor=actor)
            self.assertEqual(request('search', self.args())[0], 401)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    unittest.main()
