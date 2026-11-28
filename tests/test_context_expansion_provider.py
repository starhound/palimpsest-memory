"""Actual standalone Hermes provider -> loopback MCP bridge -> FastMCP -> Service.

Only synthetic SQLite data. The bridge binds a server-owned authenticated
principal in Python; it is NOT a claim of network-authenticated MCP support,
live retrieval usefulness, model delivery or injection resistance.
"""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from adapters import context_schema
from contracts.operations import REGISTRY
from palimpsest.improvements import serialize_context_packet
from tests import test_expansion_composition as composition
from tests.test_hermes_provider_isolation import load_provider
from tests.test_query_expansion import POLICY, QUERY
from tests.test_search_pagination_transports import _payload


class HermesExpansionProviderTests(unittest.TestCase):
    events = composition.ExpansionCompositionTests.events

    def remember(self, *args, **kwargs):
        fact = composition.ExpansionCompositionTests.remember(self, *args, **kwargs)
        self.store.provenance_repair(fact['id'], user_confirmed=True,
                                     source_ref='synthetic provider-composition evidence')
        return fact

    def setUp(self):
        try:
            from adapters import palimpsest_mcp as adapter
        except ImportError as exc:
            self.skipTest(f'optional MCP extra unavailable: {exc}')
        composition.ExpansionCompositionTests.setUp(self)
        self.adapter = adapter
        self.actors = {}
        for label, role, workspace in (('writer', 'read-write', 'w'),
                                       ('reader', 'agent', 'w'),
                                       ('foreign', 'read-write', 'other')):
            token = 'hermes-composition-fixture-' + label
            self.service.security.provision(label, 'test', workspace, role, token=token)
            self.actors[label] = self.service.security.authenticate(token)
        self.actor = 'writer'
        scoped = SimpleNamespace(dispatch=lambda op, args: self.service.dispatch(
            op, args, principal=self.actors[self.actor]))
        active = patch.object(adapter, '_service', scoped)
        active.start()
        self.addCleanup(active.stop)
        self.requests = []
        self.results = []
        fixture = self

        class MCPBridge(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fixture.requests.append(request)
                if request['method'] != 'tools/call':
                    raise AssertionError('fixture never initializes or reconnects')
                params = request['params']
                try:
                    # Actual FastMCP validation/dispatch, not a fake tool result.
                    result = _payload(asyncio.run(adapter.mcp.call_tool(
                        params['name'], params['arguments'])))
                    fixture.results.append(result)
                    payload = {'content': [{'type': 'text', 'text': json.dumps(result)}]}
                except Exception:
                    # Model-facing errors carry no raw exception/policy diagnostics.
                    payload = {'isError': True, 'content': [{'type': 'text', 'text': 'fixture tool error'}]}
                wire = json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': payload}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), MCPBridge)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.module = load_provider()
        self.provider = self.module.PalimpsestProvider({
            'base_url': f'http://127.0.0.1:{self.server.server_port}/mcp'})

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def args(self, operation, **kwargs):
        args = dict(query=QUERY, expansion_policy=dict(POLICY), negative=['replication'])
        if operation == 'context_packet':
            args['budget'] = 20000
        return dict(args, **kwargs)

    def call(self, operation, **kwargs):
        return json.loads(self.provider.handle_tool_call('memory_' + operation,
                                                        self.args(operation, **kwargs)))

    def rows(self, operation, result):
        return result['items' if operation == 'context_packet' else 'attributions']

    def clear_events(self):
        with self.store._connection(write=True) as db:
            db.execute('DELETE FROM attribution_events')

    def test_registered_schema_parity_and_write_classification(self):
        actual = {tool.name: tool for tool in asyncio.run(self.adapter.mcp.list_tools())}
        hermes = {tool['name']: tool for tool in self.provider.get_tool_schemas()}
        for operation in ('context_packet', 'retrieval_attribution'):
            name = 'memory_' + operation
            tool = hermes[name]
            self.assertFalse(tool['annotations']['readOnlyHint'])
            self.assertTrue(REGISTRY[operation].mutating)
            self.assertEqual(REGISTRY[operation].permission, 'write')
            self.assertTrue(REGISTRY[operation].principal_required)
            self.assertFalse(REGISTRY[operation].idempotent)
            expected = REGISTRY[operation].args - set(context_schema.EXCLUDED_ARGUMENTS.get(name, {}))
            expected |= set(context_schema.REFUSAL_FIELDS.get(name, ()))
            self.assertEqual(set(tool['parameters']['properties']), expected)
            self.assertEqual(set(tool['parameters']['properties']), set(actual[name].inputSchema['properties']))
            self.assertEqual(tool['parameters']['required'], actual[name].inputSchema['required'])
            self.assertIn('expansion_policy', tool['parameters']['properties'])
            description = tool['description']
            self.assertIn('expansion_policy selects', description)
            if 'typo_policy' in description:
                typo_refusal = description.index('typo_policy')
                expansion_support = description.index('expansion_policy selects')
                self.assertLess(typo_refusal, expansion_support)
                self.assertRegex(description[typo_refusal:expansion_support], r'unsupported|refused')

    def test_actual_provider_composition_preserves_query_citations_and_finite_diagnostics(self):
        fact = self.remember('Cedar postgresql database 界面')
        for operation in ('retrieval_attribution', 'context_packet'):
            self.clear_events()
            result = self.call(operation, as_of='2001-01-01T00:00:00Z', prefetch=True)
            self.assertNotIn('error', result)
            self.assertEqual(result['query'], QUERY)
            row = self.rows(operation, result)[0]
            self.assertEqual(row['id'], fact['id'])
            self.assertEqual(row['content'], fact['content'])
            self.assertEqual(row['citation']['revision_id'], fact['id'])
            self.assertEqual(row['expansion_retrieval']['original_query'], QUERY)
            self.assertEqual(row['expansion_retrieval']['rules'], {'postgres-engine': ['postgres', 'postgresql']})
            self.assertTrue(set(row['expansion_retrieval']).isdisjoint({'candidates', 'work', 'filtered'}))
            self.assertNotIn('expansion_retrieval', result)
            persisted = self.events()[0]['query']
            metadata = json.loads(persisted)
            self.assertEqual(metadata['policy_version'], 'retrieval-attribution-v2')
            self.assertEqual(metadata['retention_policy'], 'explicit-scoped-purge-v1')
            self.assertRegex(metadata['query_hash'], r'^hmac-sha256-v1:[0-9a-f]{64}$')
            self.assertNotIn(QUERY, persisted)
            sent = self.requests[-1]['params']
            self.assertEqual(sent['name'], 'memory_' + operation)
            self.assertEqual(sent['arguments'], self.args(operation, as_of='2001-01-01T00:00:00Z', prefetch=True))
            audit = self.store.audit_list(operation=operation)[0]
            self.assertEqual((audit['outcome'], audit['principal']), ('ok', 'writer/test'))

    def test_packet_exact_multibyte_bytes_fit_and_one_byte_less_whole_item_omission(self):
        self.remember('Cedar postgresql database 界面')
        args = self.args('context_packet')
        for _ in range(5):
            wire = self.provider.handle_tool_call('memory_context_packet', args)
            packet = json.loads(wire)
            self.assertEqual(wire.encode('utf-8'), serialize_context_packet(self.results[-1]))
            self.assertEqual(len(wire.encode('utf-8')), packet['serialized_bytes'])
            self.assertTrue(packet['items'])
            self.assertEqual(packet['_palimpsest_data_policy'], self.results[-1]['_palimpsest_data_policy'])
            if args['budget'] == packet['serialized_bytes']:
                break
            args['budget'] = packet['serialized_bytes']
        else:
            self.fail('exact fit did not converge')
        self.assertLessEqual(packet['serialized_bytes'], args['budget'])
        exact_events = self.events()
        args['budget'] -= 1
        wire = self.provider.handle_tool_call('memory_context_packet', args)
        omitted = json.loads(wire)
        self.assertEqual(omitted['items'], [])
        self.assertEqual(omitted['data_frames'], [])
        self.assertEqual(omitted['omitted_count'], 1)
        self.assertTrue(omitted['truncated'])
        self.assertNotIn('expansion_retrieval', wire)
        self.assertEqual(wire.encode('utf-8'), serialize_context_packet(self.results[-1]))
        self.assertEqual(len(wire.encode('utf-8')), omitted['serialized_bytes'])
        self.assertLessEqual(omitted['serialized_bytes'], args['budget'])
        # Existing pre-packing supply events are preserved, not delivery evidence.
        self.assertEqual(self.events(), exact_events)

    def test_expansion_is_opt_in_deterministic_and_never_added_to_automatic_prefetch(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            args = self.args(operation)
            args.pop('expansion_policy')
            for policy_args in (args, dict(args, expansion_policy=None)):
                result = json.loads(self.provider.handle_tool_call('memory_' + operation, policy_args))
                self.assertTrue(result['abstained'])
                self.assertNotIn('expansion_retrieval', json.dumps(result))
                self.assertEqual(self.events(), [])
            first = self.call(operation)
            second = self.call(operation)
            self.assertEqual(first, second)
            self.assertFalse(first['abstained'])
            self.assertEqual(len(self.events()), 1)
            self.clear_events()
        self.provider._ready = True
        self.assertEqual(self.provider.prefetch(QUERY), '')
        sent = self.requests[-1]['params']
        self.assertEqual(sent['name'], 'memory_search_hybrid')
        self.assertEqual(sent['arguments']['query'], QUERY)
        self.assertTrue(sent['arguments']['prefetch'])
        self.assertNotIn('expansion_policy', sent['arguments'])
        self.assertEqual(self.events(), [])

    def test_negative_filter_and_exact_first_do_not_top_up_or_leak_diagnostics(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            denied = self.call(operation, negative=['POSTGRESQL DATABASE'])
            self.assertTrue(denied['abstained'])
            self.assertNotIn('expansion_retrieval', json.dumps(denied))
            self.assertEqual(self.events(), [])
        self.remember(QUERY + ' excluded')
        for operation in ('retrieval_attribution', 'context_packet'):
            denied = self.call(operation, negative=['excluded'])
            self.assertTrue(denied['abstained'])
            self.assertNotIn('expansion_retrieval', json.dumps(denied))
            self.assertEqual(self.events(), [])

    def test_server_scope_temporal_and_prefetch_never_widen(self):
        good = self.remember('Cedar postgresql database')
        for field, value in (('workspace', 'other'), ('namespace', 'other'),
                             ('t_valid', '2999-01-01T00:00:00Z')):
            hidden = self.remember('Cedar postgresql database HIDDEN_SENTINEL')
            with self.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {field}=? WHERE id=?', (value, hidden['id']))
        self.remember('Cedar postgresql database HIDDEN_SENTINEL', visibility='private',
                      owner_agent='other', owner_deployment='other')
        self.remember('Cedar postgresql database HIDDEN_SENTINEL', visibility='agent',
                      owner_agent='other', owner_deployment='other')
        operational = self.remember('Cedar postgresql database OPERATIONAL_SENTINEL', category='operational')
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_invalid='2002-01-01T00:00:00Z' WHERE id=?", (good['id'],))
        for operation in ('retrieval_attribution', 'context_packet'):
            result = self.call(operation, prefetch=True, as_of='2001-01-01T00:00:00Z')
            self.assertEqual([r['id'] for r in self.rows(operation, result)], [good['id']])
            self.assertNotIn('HIDDEN_SENTINEL', json.dumps(result))
            self.assertNotIn('OPERATIONAL_SENTINEL', json.dumps(result))
            self.assertTrue(self.call(operation, prefetch=True)['abstained'])
            current = self.call(operation)
            self.assertEqual([r['id'] for r in self.rows(operation, current)], [operational['id']])

    def test_read_only_evaluation_and_scope_refusals_are_before_network(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            name = 'memory_' + operation
            for field in ('namespace', 'workspace', 'principal', 'base_url', 'owner_agent'):
                response = json.loads(self.provider.handle_tool_call(name, dict(self.args(operation), **{field: 'spoof'})))
                self.assertIn('error', response)
            response = self.call(operation, expansion_policy=dict(POLICY, workspace='spoof'))
            self.assertIn('error', response)
            self.provider.read_only = True
            response = self.call(operation)
            self.assertEqual(response['error'], 'evaluation provider is read-only')
            self.provider.read_only = False
        self.assertEqual(self.requests, [])
        self.assertEqual(self.events(), [])
        for name, kwargs in (('memory_context_packet', {'typo_policy': {'terms': ['cedarr']}}),
                             ('memory_search_page', {'expansion_policy': dict(POLICY)}),
                             ('memory_embedding_search', {'expansion_policy': dict(POLICY)})):
            result = json.loads(self.provider.handle_tool_call(name, dict(query=QUERY, **kwargs)))
            self.assertIn('error', result)
        self.assertEqual(self.requests, [])

    def test_actual_service_write_permission_denial_and_writer_recovery(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            for actor in ('reader', 'foreign'):
                self.actor = actor
                before = len(self.requests)
                denied = self.call(operation)
                self.assertIn('error', denied)
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                self.assertEqual(len(self.requests), before + 1)  # no mutation replay
                self.assertEqual(self.events(), [])
            self.actor = 'writer'
            self.assertFalse(self.call(operation)['abstained'])
            self.clear_events()

    def test_invalid_policy_and_envelope_floor_have_no_event_and_no_replay(self):
        self.remember('Cedar postgresql database')
        for operation in ('retrieval_attribution', 'context_packet'):
            for policy in ({}, dict(POLICY, aliases=['invented']), dict(POLICY, max_work=1)):
                before = len(self.requests)
                denied = self.call(operation, expansion_policy=policy)
                self.assertIn('error', denied)
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                self.assertEqual(len(self.requests), before + 1)
                self.assertEqual(self.events(), [])
        with patch.object(self.store, 'search', wraps=self.store.search) as search:
            self.assertIn('error', self.call('context_packet', budget=1))
        search.assert_not_called()
        self.assertEqual(self.events(), [])
        self.assertFalse(self.call('context_packet')['abstained'])

    def test_event_failure_rolls_back_all_writes_and_provider_does_not_retry(self):
        self.remember('Cedar postgresql database first')
        self.remember('Cedar postgresql database second')
        for operation in ('retrieval_attribution', 'context_packet'):
            successes = sum(a['outcome'] == 'ok' for a in self.store.audit_list(operation=operation))
            with composition.inject_second_attribution_write_failure(self.store, 'injected provider failure'):
                before = len(self.requests)
                denied = self.call(operation)
                self.assertIn('error', denied)
                self.assertNotIn('injected provider', json.dumps(denied))
                self.assertNotIn('expansion_retrieval', json.dumps(denied))
                self.assertEqual(len(self.requests), before + 1)
                self.assertEqual(self.events(), [])
                audit = self.store.audit_list(operation=operation)
                self.assertEqual(audit[0]['outcome'], 'error')
                self.assertEqual(sum(a['outcome'] == 'ok' for a in audit), successes)
            self.assertEqual(self.events(), [])
            self.assertEqual(len(self.rows(operation, self.call(operation))), 2)
            self.clear_events()


if __name__ == '__main__':
    unittest.main()
