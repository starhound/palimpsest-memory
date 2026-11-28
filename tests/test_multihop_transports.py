"""Exercise actual public registries/HTTP/CLI and the standalone Hermes adapter."""
import asyncio
import contextlib
import io
import json
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from palimpsest.cli import main as cli_main
from palimpsest.relationship_policy import DEFAULTS, MAXIMA
from tests import test_multihop_relationships as core
from tests.test_search_pagination_transports import _payload
from tests.test_temporal_expiry_parity import PalimpsestProvider, TOOLS


class MultihopTransportTests(unittest.TestCase):
    setUp = core.MultihopTests.setUp
    fixture = core.MultihopTests.fixture
    remember = core.MultihopTests.remember
    query = core.MultihopTests.query

    def args(self):
        return {'query': self.query, 'limit': 10, 'relationship_policy': {'max_hops': 2}}

    def check(self, response, ids):
        self.assertEqual([r['id'] for r in response['results']], ids)
        self.assertEqual(response['relationship_retrieval']['evidence_policy'], 'lexical_chain_not_entailment')
        self.assertEqual(response['results'][0]['relationship_chain']['revision_ids'], ids)
        self.assertEqual(response['retrieval_reason_trace']['traced_result_count'], len(ids))
        self.assertEqual(response['results'][0]['retrieval_reason_trace']['version'], 'retrieval-reason-trace-v1')
        self.assertEqual(response['results'][0]['retrieval_reason_trace']['transformations'][0]['kind'],
                         'relationship_chain')

    def test_cli_and_hermes_forward_chains_and_refuse_bad_combinations(self):
        ids = self.fixture()
        provider = PalimpsestProvider({})
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix('memory_'), args)
        self.check(json.loads(provider.handle_tool_call('memory_search_hybrid', self.args())), ids)
        schema = next(t for t in TOOLS if t['name'] == 'memory_search_hybrid')['parameters']['properties']['relationship_policy']
        self.assertFalse(schema['additionalProperties'])
        for key, default in DEFAULTS.items():
            self.assertEqual(schema['properties'][key]['default'], default)
            self.assertEqual(schema['properties'][key]['maximum'], MAXIMA[key])
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_search_hybrid', dict(self.args(), overlap_end='2026-02-01T00:00:00Z'))))
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_search_page', self.args())))
        output = io.StringIO()
        with patch.object(sys, 'argv', ['palimpsest', '--db', str(self.db_path), '--namespace', 'n', '--workspace', 'w',
                                     'search', self.query, '--limit', '10', '--relationship-policy', '{"max_hops":2}']), contextlib.redirect_stdout(output):
            cli_main()
        self.check(json.loads(output.getvalue()), ids)

    def test_actual_mcp_registry_recall_bounds_and_refusals(self):
        from adapters import palimpsest_mcp as adapter
        ids = self.fixture()

        async def exercise():
            tools = {t.name: t for t in await adapter.mcp.list_tools()}
            for name in ('memory_search', 'memory_search_hybrid'):
                self.assertIn('relationship_policy', tools[name].inputSchema['properties'])
                self.check(_payload(await adapter.mcp.call_tool(name, self.args())), ids)
                bounded = _payload(await adapter.mcp.call_tool(name, dict(self.args(), relationship_policy={'max_work': 1})))
                self.assertEqual(bounded['results'], [])
                self.assertTrue(bounded['relationship_retrieval']['truncated'])
                with self.assertRaises(Exception):
                    await adapter.mcp.call_tool(name, dict(self.args(), overlap_start='2026-01-01T00:00:00Z'))
                with self.assertRaises(Exception):
                    await adapter.mcp.call_tool(name, dict(self.args(), relationship_policy={'max_hops': 4}))
            for name in ('memory_search_page', 'memory_embedding_search'):
                with self.assertRaises(Exception):
                    await adapter.mcp.call_tool(name, self.args())
        with patch.object(adapter, '_service', self.service):
            asyncio.run(exercise())

    def test_authenticated_http_chains_authority_and_negative_boundaries(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        ids = self.fixture()
        self.service.security.provision('a', 'd', 'w', 'admin', token='multihop-test-token')
        handler = type('MultihopHTTP', (APIHandler,), {'service': self.service, 'security': self.service.security})
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(op, args, token='multihop-test-token'):
            req = Request(f'http://127.0.0.1:{server.server_port}/v1/dispatch',
                          data=json.dumps({'operation': op, 'args': args}).encode(),
                          headers={'Authorization': 'Bearer '+token, 'Content-Type': 'application/json'})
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
                self.check(response['result'], ids)
                self.assertEqual(request(op, dict(self.args(), overlap_end='2026-02-01T00:00:00Z'))[0], 400)
                self.assertEqual(request(op, dict(self.args(), relationship_policy={'max_hops': True}))[0], 400)
                self.assertEqual(request(op, dict(self.args(), principal='spoof'))[0], 403)
            for op in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
                status, response = request(op, self.args())
                self.assertEqual(status, 400)
                self.assertEqual(response['error']['code'], 'unsupported_argument')
            self.assertEqual(request('search', self.args(), token='unknown')[0], 401)
            with self.store._connection(write=True) as db:
                db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='d' WHERE id=?", (ids[1],))
            denied = request('search', self.args())[1]['result']
            self.assertEqual(denied['results'], [])
            self.assertNotIn('retrieval_reason_trace', denied)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    unittest.main()
