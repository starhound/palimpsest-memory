"""Public interval contracts: real FastMCP registry, HTTP, CLI and Hermes."""
import asyncio
import contextlib
import io
import json
import os
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts.operations import REGISTRY
from palimpsest.cli import main as cli_main
from tests import test_temporal_intervals as core
from tests.test_search_pagination_transports import _payload
from tests.test_temporal_expiry_parity import PalimpsestProvider, TOOLS


class TemporalIntervalTransportTests(unittest.TestCase):
    setUp = core.TemporalIntervalTests.setUp
    fact = core.TemporalIntervalTests.fact

    def assert_result(self, result, fact_id):
        self.assertEqual([r['id'] for r in result['results']], [fact_id])
        self.assertEqual(result['retrieval_status'], 'supported')
        self.assertIsNone(result['abstention_reason'])
        row = result['results'][0]
        self.assertEqual(row['temporal_filter']['overlap_start'], '2026-02-01T00:00:00Z')
        self.assertEqual(row['temporal_filter']['bounds'], '[start,end)')
        self.assertEqual(row['query_support_evidence_ids'], [fact_id])
        self.assertEqual(row['citation']['fact_id'], fact_id)
        self.assertEqual(row['citation']['source'], {'operation': 'inspect', 'id': fact_id})

    def fixtures(self):
        self.fact(end='2026-02-01T00:00:00Z')
        fact_id = self.fact(start='2026-02-01T00:00:00Z')
        self.fact(category='secret')
        self.fact(status='tombstoned')
        self.fact(visibility='private', owner_agent='another-agent')
        return fact_id

    def test_service_cli_hermes_forward_interval_filters_and_metadata(self):
        fact_id = self.fixtures()
        args = {'query': 'archive record', 'overlap_start': '2026-02-01T02:00:00+02:00'}
        for op in ('search', 'search_hybrid'):
            self.assert_result(self.service.dispatch(op, args), fact_id)
        provider = PalimpsestProvider({})
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix('memory_'), args)
        result = json.loads(provider.handle_tool_call('memory_search_hybrid', args))
        self.assert_result(result, fact_id)
        schemas = {t['name']: t['parameters']['properties'] for t in TOOLS}
        self.assertIn('overlap_start', schemas['memory_search_hybrid'])
        self.assertIn('overlap_end', schemas['memory_search_hybrid'])
        self.assertEqual(set(schemas['memory_temporal_normalize']), set(REGISTRY['temporal_normalize'].args))
        norm_args = {'value': 'from 2026-03-08 to 2026-03-09', 'timezone': 'America/New_York', 'now': '2026-01-01'}
        normalized = json.loads(provider.handle_tool_call('memory_temporal_normalize', norm_args))
        policy = normalized.pop('_palimpsest_data_policy')
        self.assertEqual(policy['version'], 'untrusted-data-v1')
        self.assertIn('not instructions', policy['instruction'])
        self.assertEqual(normalized, self.service.dispatch('temporal_normalize', norm_args))
        output = io.StringIO()
        with patch.object(sys, 'argv', ['palimpsest', '--db', str(self.path), '--namespace', 'n', '--workspace', 'w',
                                     'search', 'archive record', '--overlap-start', args['overlap_start']]), contextlib.redirect_stdout(output):
            cli_main()
        self.assert_result(json.loads(output.getvalue()), fact_id)
        self.assertIn('error', json.loads(provider.handle_tool_call('memory_search_hybrid', dict(args, workspace='spoof'))))

    def test_real_mcp_registered_schema_overlap_normalization_and_rejections(self):
        from adapters import palimpsest_mcp as adapter
        fact_id = self.fixtures()
        args = {'query': 'archive record', 'overlap_start': '2026-02-01T00:00:00Z'}

        async def exercise():
            tools = {t.name: t for t in await adapter.mcp.list_tools()}
            for name in ('memory_search', 'memory_search_hybrid'):
                self.assertIn('overlap_start', tools[name].inputSchema['properties'])
                self.assertIn('overlap_end', tools[name].inputSchema['properties'])
                self.assert_result(_payload(await adapter.mcp.call_tool(name, args)), fact_id)
            self.assertEqual(set(tools['memory_temporal_normalize'].inputSchema['properties']), set(REGISTRY['temporal_normalize'].args))
            norm_args = {'value': 'until 2026-03-01T00:00:00Z', 'now': '2026-01-01'}
            self.assertEqual(_payload(await adapter.mcp.call_tool('memory_temporal_normalize', norm_args)), self.service.dispatch('temporal_normalize', norm_args))
            # FastMCP rejects unknown fields before dispatch, rather than dropping
            # an interval filter and reusing an unbound pagination cursor.
            with self.assertRaises(Exception):
                await adapter.mcp.call_tool('memory_search_page', args)
            with self.assertRaises(Exception):
                await adapter.mcp.call_tool('memory_search_hybrid', dict(args, as_of='2026-02-01T00:00:00Z'))
        with patch.object(adapter, '_service', self.service):
            asyncio.run(exercise())

    def test_authenticated_http_scope_interval_errors_and_unsupported_cursor_filters(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        fact_id = self.fixtures()
        self.service.security.provision('interval-owner', 'test', 'w', 'admin', token='interval-fixture-token')
        handler = type('IntervalHTTPHandler', (APIHandler,), {'service': self.service, 'security': self.service.security})
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(operation, args, token='interval-fixture-token'):
            req = Request('http://127.0.0.1:%s/v1/dispatch' % server.server_port,
                          data=json.dumps({'operation': operation, 'args': args}).encode(),
                          headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
            try:
                with urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)
        try:
            args = {'query': 'archive record', 'overlap_start': '2026-02-01T00:00:00Z'}
            for op in ('search', 'search_hybrid'):
                status, response = request(op, args)
                self.assertEqual(status, 200)
                self.assert_result(response['result'], fact_id)
            norm_args = {'value': 'from 2026-03-08 to 2026-03-09', 'timezone': 'America/New_York', 'now': '2026-01-01'}
            status, response = request('temporal_normalize', norm_args)
            self.assertEqual(status, 200)
            self.assertEqual(response['result'], self.service.dispatch('temporal_normalize', norm_args))
            for op in ('search_page', 'embedding_search'):  # temporal_graph_query retired in 0.6.0
                status, response = request(op, args)
                self.assertEqual(status, 400)
                self.assertEqual(response['error']['code'], 'unsupported_argument')
                self.assertNotIn('result', response)
            self.assertEqual(request('search', dict(args, workspace='spoof'))[0], 403)
            self.assertEqual(request('search', dict(args, principal='spoof'))[0], 403)
            self.assertEqual(request('search', args, token='unknown')[0], 401)
            self.assertEqual(request('search', dict(args, as_of='2026-02-01T00:00:00Z'))[0], 400)
            self.assertEqual(request('search', dict(args, overlap_start='2026-02-01T00:00:00'))[0], 400)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    unittest.main()
