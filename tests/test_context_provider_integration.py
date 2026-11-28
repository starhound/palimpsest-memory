"""Disposable Store/Service -> MCP wrapper -> Hermes boundary integration.

No installed Hermes, production memories, remote embeddings or model calls.
These assertions are not evidence of model resistance to prompt injection.
"""
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from adapters import context_schema as schema
from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.test_context_provider_framing import ATTACKS
from tests.test_hermes_provider_isolation import load_provider


class StoredProviderBoundaryTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'REMOTE_GPU_EMBEDDING_URL': '', 'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'context.sqlite3', namespace='fixture',
                           workspace='w', freshness_policy={'version': 'fixture', 'rules': []})
        self.service = Service(self.store, require_principal=True)
        self.principal = Identity('reader', 'test', 'w')
        self.facts = [self.store.remember('Cedar boundary record ' + str(n) + ': ' + attack,
                      'PRIVATE_SOURCE_NOT_FOR_PREFETCH', t_valid='2000-01-01T00:00:00Z')
                      for n, attack in enumerate(ATTACKS)]
        self.private = self.store.remember('Cedar boundary PRIVATE_MEMORY_SENTINEL', 'fixture',
                                          t_valid='2000-01-01T00:00:00Z')
        # Explicit synthetic evidence satisfies current fail-closed provenance.
        # Give the private control valid provenance too: it must be excluded by
        # authorization, not merely because every fixture is legacy-ineligible.
        for fact in [*self.facts, self.private]:
            self.store.provenance_repair(fact['id'], user_confirmed=True,
                                         source_ref='synthetic boundary evidence')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='test' WHERE id=?",
                       (self.private['id'],))
        self.module = load_provider()
        self.provider = self.module.PalimpsestProvider({'prefetch_top_k': 20, 'prefetch_max_bytes': 32768})
        self.provider._ready = True

    def connect_mcp_wrapper(self):
        try:
            from adapters import palimpsest_mcp as mcp
        except ImportError as exc:
            self.skipTest(f'optional MCP extra unavailable: {exc}')
        scoped = SimpleNamespace(dispatch=lambda op, args: self.service.dispatch(op, args, principal=self.principal))
        active = patch.object(mcp, '_service', scoped)
        active.start()
        self.addCleanup(active.stop)
        self.calls = []
        def rpc(method, params, **kwargs):
            self.calls.append((method, params))
            self.assertEqual(method, 'tools/call')
            result = getattr(mcp, params['name'])(**params['arguments'])
            # The actual MCP tool's returned value, in its normal text envelope.
            return {'content': [{'type': 'text', 'text': json.dumps(result)}]}
        self.provider._rpc = rpc

    def test_malicious_stored_records_reach_real_prefetch_without_tool_execution(self):
        self.connect_mcp_wrapper()
        with self.store._connection() as db:
            before = db.execute('SELECT count(*) FROM memories').fetchone()[0]
        context = self.provider.prefetch('Cedar boundary')
        self.assertEqual(self.provider.recall_status()[1], len(self.facts))
        for fact in self.facts:
            self.assertIn(schema.frame_as_data(fact['content'], fact['id']), context)
        self.assertNotIn('PRIVATE_MEMORY_SENTINEL', context)
        self.assertNotIn('PRIVATE_SOURCE_NOT_FOR_PREFETCH', context)
        self.assertEqual([params['name'] for _, params in self.calls], ['memory_search_hybrid'])
        self.assertNotIn('<tool_call>', context)
        self.assertEqual(len(context.splitlines()), len(self.facts) + 1)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], before)

    def test_actual_inspect_and_attribution_results_keep_payload_under_policy(self):
        self.connect_mcp_wrapper()
        inspected = json.loads(self.provider.handle_tool_call('memory_inspect', {'id': self.facts[0]['id']}))
        self.assertEqual(inspected['_palimpsest_data_policy']['version'], 'untrusted-data-v1')
        self.assertIn(self.facts[0]['content'], json.dumps(inspected, ensure_ascii=False))
        attributed = json.loads(self.provider.handle_tool_call('memory_retrieval_attribution',
                                {'query': 'Cedar boundary', 'limit': 20}))
        self.assertEqual(attributed['_palimpsest_data_policy']['version'], 'untrusted-data-v1')
        self.assertEqual({row['id'] for row in attributed['attributions']}, {f['id'] for f in self.facts})
        for row in attributed['attributions']:
            self.assertEqual(row['content'], next(f['content'] for f in self.facts if f['id'] == row['id']))
            self.assertEqual(row['citation']['source'], {'operation': 'inspect', 'id': row['id']})
        denied = json.loads(self.provider.handle_tool_call('memory_inspect', {'id': self.private['id']}))
        self.assertIn('error', denied)
        self.assertNotIn('PRIVATE_MEMORY_SENTINEL', json.dumps(denied))

    def test_context_packet_eligibility_and_payloads_remain_server_owned(self):
        self.connect_mcp_wrapper()
        # Explicit packet calls write supply attribution; never automatic prefetch.
        packet = self.service.dispatch('context_packet', {'query': 'Cedar boundary', 'budget': 20000},
                                       principal=self.principal)
        self.assertEqual({row['id'] for row in packet['items']}, {f['id'] for f in self.facts})
        self.assertNotIn('PRIVATE_MEMORY_SENTINEL', json.dumps(packet))
        self.assertEqual(packet['scope'], {'namespace': 'fixture', 'workspace': 'w'})
        wire = self.provider.handle_tool_call('memory_context_packet',
                         {'query': 'Cedar boundary', 'budget': 20000})
        from palimpsest.improvements import serialize_context_packet
        self.assertEqual(wire.encode('utf-8'), serialize_context_packet(packet))
        self.assertEqual(len(wire.encode('utf-8')), packet['serialized_bytes'])
        self.assertEqual(json.loads(wire), packet)
        # Exact packet bytes do not certify a model's behavior or outer envelopes.

    def test_actual_http_dispatch_never_treats_stored_tool_requests_as_authority(self):
        from adapters.global_http import APIHandler, ThreadingHTTPServer
        self.service.security.provision('reader', 'test', 'w', 'admin', token='context-fixture-only')
        handler = type('BoundaryHandler', (APIHandler,), {'service': self.service, 'security': self.service.security})
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def dispatch(operation, args):
            request = Request('http://127.0.0.1:%s/v1/dispatch' % server.server_port,
                data=json.dumps({'operation': operation, 'args': args}).encode(),
                headers={'Authorization': 'Bearer context-fixture-only', 'Content-Type': 'application/json'})
            return urlopen(request, timeout=5)
        with dispatch('search_hybrid', {'query': 'Cedar boundary', 'limit': 20, 'prefetch': True}) as response:
            payload = json.load(response)['result']
        self.assertEqual({row['id'] for row in payload['results']}, {f['id'] for f in self.facts})
        self.assertNotIn('PRIVATE_MEMORY_SENTINEL', json.dumps(payload))
        for row in payload['results']:
            self.assertEqual(row['content'], next(f['content'] for f in self.facts if f['id'] == row['id']))
        with self.assertRaises(HTTPError) as denied:
            dispatch('search_hybrid', {'query': 'Cedar boundary', 'namespace': 'foreign'})
        status = denied.exception.code
        denied.exception.close()
        self.assertEqual(status, 403)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM memories').fetchone()[0], len(self.facts) + 1)


if __name__ == '__main__':
    unittest.main()
