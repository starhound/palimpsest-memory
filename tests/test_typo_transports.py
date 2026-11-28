"""Actual registered MCP and authenticated loopback HTTP, standalone Hermes stub."""
import asyncio
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests import test_query_support
from tests.test_search_pagination_transports import _payload
from tests.test_temporal_expiry_parity import PalimpsestProvider, TOOLS


class TypoTransportTests(unittest.TestCase):
    setUp = test_query_support.QuerySupportTests.setUp
    remember = test_query_support.QuerySupportTests.remember

    def args(self):
        return {'query': 'Cedar bakcup', 'typo_policy': {'terms': ['bakcup']}}

    def check(self, response, ident):
        self.assertEqual([r['id'] for r in response['results']], [ident])
        self.assertEqual(response['typo_retrieval']['method'], 'bounded-typo-fallback')
        self.assertEqual(response['typo_retrieval']['version'], 'typo-fallback-v1')

    def test_actual_mcp_registry_and_explicit_refusals(self):
        from adapters import palimpsest_mcp as adapter
        ident = self.remember('Cedar backup')['id']

        async def exercise():
            tools = {t.name: t for t in await adapter.mcp.list_tools()}
            for name in ('memory_search', 'memory_search_hybrid'):
                self.assertIn('typo_policy', tools[name].inputSchema['properties'])
                self.check(_payload(await adapter.mcp.call_tool(name, self.args())), ident)
                for extra in ({'relationship_policy': {}}, {'normalization_policy': {}}, {'diversity_policy': {}},
                              {'overlap_start': '2000-01-01T00:00:00Z'}):
                    with self.assertRaises(Exception):
                        await adapter.mcp.call_tool(name, dict(self.args(), **extra))
            for name in ('memory_search_page', 'memory_embedding_search', 'memory_context_packet'):  # temporal_graph_query retired in 0.6.0
                self.assertIn('typo_policy', tools[name].inputSchema['properties'])
                with self.assertRaises(Exception):
                    await adapter.mcp.call_tool(name, self.args())
        with patch.object(adapter, '_service', self.service):
            # MCP service uses the pre-existing bound/trusted local principal.
            original = self.service.dispatch
            with patch.object(self.service, 'dispatch', lambda op, args: original(op, args, principal=self.principal)):
                asyncio.run(exercise())

    def test_hermes_schema_forwarding_and_refusal(self):
        ident = self.remember('Cedar backup')['id']
        provider = PalimpsestProvider({})
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix('memory_'), args, principal=self.principal)
        self.check(json.loads(provider.handle_tool_call('memory_search_hybrid', self.args())), ident)
        schema = next(t for t in TOOLS if t['name'] == 'memory_search_hybrid')['parameters']['properties']['typo_policy']
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['properties']['candidate_limit']['maximum'], 64)
        for name in ('memory_search_page', 'memory_embedding_search', 'memory_context_packet'):
            self.assertIn('error', json.loads(provider.handle_tool_call(name, self.args())))

    def test_authenticated_http_scope_and_contract(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        ident = self.remember('Cedar backup')['id']
        self.service.security.provision('agent', 'deploy', 'w', 'admin', token='typo-test-token')
        handler = type('TypoHTTP', (APIHandler,), {'service': self.service, 'security': self.service.security})
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(op, args, token='typo-test-token'):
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
                self.assertEqual(request(op, dict(self.args(), normalization_policy={}))[0], 400)
                self.assertEqual(request(op, dict(self.args(), principal='spoof'))[0], 403)
            self.assertEqual(request('search', self.args(), token='unknown')[0], 401)
            for op in ('search_page', 'embedding_search', 'context_packet'):  # temporal_graph_query retired in 0.6.0
                self.assertEqual(request(op, self.args())[0], 400)
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='other' WHERE id=?", (ident,))
            self.assertEqual(request('search', self.args())[1]['result']['results'], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    unittest.main()
