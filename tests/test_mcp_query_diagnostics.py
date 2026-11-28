"""Issue 25: actual MCP registry and registry-auth HTTP, synthetic DB only."""
import asyncio
import copy
import inspect
import json
import unittest
from unittest.mock import patch

from adapters import palimpsest_mcp as mcp
from adapters.contract_parity import (
    check_mcp_annotation_parity, check_mcp_schema_parity, check_mcp_type_parity,
)
from contracts.operations import ARGUMENT_METADATA, REGISTRY
from evaluation.offline import remember
from palimpsest.service import Service
from tests import test_mcp_authorization_finish as authorization
from tests.test_search_pagination_transports import _payload


class McpQueryDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.harness = authorization.McpAuthorizationFinishTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.service = self.harness.service
        self.store = self.service.store
        self.admin = self.service.security.authenticate('synthetic-admin')
        self.rows = []

    def fact(self, content='nebula calibration', **kwargs):
        row = remember(self.service, content, **kwargs)
        self.rows.append(row)
        return row

    def assert_safe(self, value):
        encoded = json.dumps(value)
        for marker in ('nebula', 'quasar', 'SENSITIVE_MARKER', 'evaluation:synthetic'):
            self.assertNotIn(marker, encoded)
        for row in self.rows:
            self.assertNotIn(row['id'], encoded)

    def bound_service(self):
        service, principal = self.service, self.admin

        class BoundService:
            def dispatch(_, operation, args):
                return service.dispatch(operation, args, principal=principal)
        return BoundService()

    def test_wrapper_forwards_query_options_inventory_and_fails_closed(self):
        self.fact()
        self.fact('quasar SENSITIVE_MARKER', category='secret')
        with patch.object(mcp, '_service', self.bound_service()):
            report = mcp.memory_retrieval_diagnostics(
                query='quasar', limit=1, scan_limit=2, prefetch=True, as_of='2026-07-01')
            self.assertEqual(report['version'], 'filter-diagnostics-query-v1')
            self.assertEqual(report['stages']['category']['rejected'], 1)
            self.assertEqual(report['returned_count'], 0)
            inventory = mcp.memory_retrieval_diagnostics()
            self.assertNotEqual(inventory['version'], report['version'])
            self.assertEqual(inventory['scoped_scanned'], 2)
            self.assert_safe(report)
            self.assert_safe(inventory)
        self.assertEqual(set(inspect.signature(mcp.memory_retrieval_diagnostics).parameters),
                         set(REGISTRY['retrieval_diagnostics'].args))
        with patch.object(mcp, '_service', Service(self.store)):
            with self.assertRaises(PermissionError):
                mcp.memory_retrieval_diagnostics(query='nebula')
        self.assert_safe(self.store.audit_list(operation='retrieval_diagnostics'))
        self.assertEqual({event['outcome'] for event in self.store.audit_list(
            operation='retrieval_diagnostics')}, {'ok', 'denied'})

    def test_live_registry_query_discovery_and_constraint_drift_sentinels(self):
        async def exercise():
            tools = await mcp.mcp.list_tools()
            self.assertTrue(check_mcp_schema_parity(tools, REGISTRY).ok)
            self.assertTrue(check_mcp_type_parity(tools, REGISTRY).ok)
            self.assertTrue(check_mcp_annotation_parity(tools, REGISTRY).ok)
            tool = next(t for t in tools if t.name == 'memory_retrieval_diagnostics')
            schema = tool.inputSchema
            self.assertEqual(set(schema['properties']), set(REGISTRY['retrieval_diagnostics'].args))
            self.assertFalse(schema['additionalProperties'])
            self.assertTrue(tool.annotations.readOnlyHint)
            self.assertFalse(schema.get('required', []))
            for field in ('limit', 'scan_limit'):
                self.assertEqual(schema['properties'][field]['minimum'], 1)
                self.assertEqual(schema['properties'][field]['maximum'], 1000)
            self.assertEqual(schema['properties']['limit']['default'], 5)
            self.assertEqual(schema['properties']['scan_limit']['default'], 200)
            query_schema = next(part for part in schema['properties']['query']['anyOf']
                                if part.get('type') == 'string')
            for constraint in ('minLength', 'maxLength'):
                canonical = ARGUMENT_METADATA['retrieval_diagnostics']['query'].to_schema()[constraint]
                self.assertEqual(query_schema[constraint], canonical)
                for mutation in ('missing', 'changed'):
                    altered = copy.deepcopy(schema)
                    prop = next(part for part in altered['properties']['query']['anyOf']
                                if part.get('type') == 'string')
                    if mutation == 'missing':
                        del prop[constraint]
                    else:
                        prop[constraint] = canonical + 1
                    report = check_mcp_type_parity([
                        {'name': tool.name, 'parameters': altered}], REGISTRY)
                    self.assertFalse(report.ok)
                    self.assertIn(constraint, report.undocumented_gaps[tool.name]['query'])
            self.fact('quasar SENSITIVE_MARKER', category='secret')
            with patch.object(mcp, '_service', self.bound_service()):
                result = _payload(await mcp.mcp.call_tool(tool.name, {'query': 'quasar', 'limit': 1}))
                self.assertEqual(result['stages']['category']['rejected'], 1)
                self.assert_safe(result)
        asyncio.run(exercise())

    def test_real_http_query_counts_scope_first_lookahead_and_audit_only(self):
        self.fact()
        self.fact('quasar SENSITIVE_MARKER', category='secret')
        before_search = self.store.search('nebula', principal=self.admin)

        async def exercise(client):
            async def report(query='nebula', **kwargs):
                response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                    dict(query=query, scan_limit=1, limit=1, **kwargs), actor='admin')
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()['result']
                self.assertFalse(result.get('isError', False), response.text)
                self.assert_safe(result)
                return json.loads(result['content'][0]['text'])

            baseline = await report()
            self.assertEqual(baseline['returned_count'], 1)
            self.assertFalse(baseline['truncated'])
            excluded = await report('quasar')
            self.assertEqual(excluded['returned_count'], 0)
            self.assertEqual(excluded['stages']['category']['rejected'], 1)
            for visibility in ('private', 'agent'):
                self.fact('nebula SENSITIVE_MARKER', visibility=visibility)
            for field in ('namespace', 'workspace'):
                row = self.fact('nebula SENSITIVE_MARKER')
                with self.store._connection(write=True) as db:
                    db.execute(f'UPDATE memories SET {field}=? WHERE id=?', ('foreign', row['id']))
            self.assertEqual(await report(), baseline)
            self.fact('unrelated SENSITIVE_MARKER')
            self.assertEqual(await report(), baseline)
            self.fact()
            with self.store._connection() as db:
                before = {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table)]
                          for table in ('memories', 'memory_fts', 'requests', 'retrieval_log', 'retention')}
            search_before_diagnostic = self.store.search('nebula', principal=self.admin)
            truncated = await report()
            self.assertTrue(truncated['truncated'])
            self.assertEqual(truncated['scoped_scanned'], 1)
            self.assertEqual(truncated['returned_count'], 1)
            self.assertEqual(self.store.search('nebula', principal=self.admin), search_before_diagnostic)
            with self.store._connection() as db:
                for table, rows in before.items():
                    self.assertEqual(rows, [tuple(row) for row in db.execute('SELECT * FROM ' + table)])
        asyncio.run(self.harness.with_app(exercise))
        self.assertEqual(len(before_search), 1)
        self.assertEqual(len(self.store.search('nebula', principal=self.admin)), 2)
        events = self.store.audit_list(operation='retrieval_diagnostics')
        self.assertEqual(len(events), 5)
        self.assertTrue(all(event['outcome'] == 'ok' for event in events))
        self.assert_safe(events)

    def test_http_role_capability_revocation_and_spoof_refusal(self):
        self.fact('quasar SENSITIVE_MARKER', category='secret')

        async def exercise(client):
            listed = await client.post('/mcp', headers={
                'Authorization': 'Bearer synthetic-reader',
                'Accept': 'application/json, text/event-stream',
                'MCP-Protocol-Version': '2025-03-26'}, json={
                    'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
            self.assertEqual(listed.status_code, 200, listed.text)
            diagnostic = next(tool for tool in listed.json()['result']['tools']
                              if tool['name'] == 'memory_retrieval_diagnostics')
            self.assertEqual(set(diagnostic['inputSchema']['properties']),
                             set(REGISTRY['retrieval_diagnostics'].args))
            self.assertTrue(diagnostic['annotations']['readOnlyHint'])
            self.assertFalse(diagnostic['inputSchema']['additionalProperties'])
            for actor in ('reader', 'writer'):
                with patch.object(self.store, 'retrieval_diagnostics', wraps=self.store.retrieval_diagnostics) as producer:
                    response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                        {'query': 'quasar', 'limit': 1}, actor=actor)
                    self.assertTrue(response.json()['result']['isError'], response.text)
                    self.assert_safe(response.json())
                    producer.assert_not_called()
            response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                {'query': 'quasar', 'limit': 1}, actor='admin')
            self.assertFalse(response.json()['result'].get('isError', False), response.text)
            self.assert_safe(response.json())
            for field in ('principal', 'namespace', 'workspace', 'agent', 'deployment',
                          'trusted_local', 'include_content', 'id', 'category'):
                with patch.object(self.service, 'dispatch', wraps=self.service.dispatch) as dispatch:
                    response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                        {'query': 'quasar', field: 'SENSITIVE_MARKER'}, actor='admin')
                    self.assertTrue(response.json()['result']['isError'], response.text)
                    self.assert_safe(response.json())
                    dispatch.assert_not_called()
            self.service.security.revoke(self.admin.credential_id, actor=self.admin)
            with patch.object(self.store, 'retrieval_diagnostics', wraps=self.store.retrieval_diagnostics) as producer:
                response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                    {'query': 'quasar'}, actor='admin')
                self.assertEqual(response.status_code, 401, response.text)
                producer.assert_not_called()
                self.assert_safe(response.json())
        asyncio.run(self.harness.with_app(exercise))

    def test_http_bounds_safe_errors_and_real_producer_validation(self):
        self.fact()

        async def exercise(client):
            for args in ({'query': ''}, {'query': 'SENSITIVE_MARKER' + 'x' * 8193}, {'query': ' '},
                         {'query': 'é' * 4097}, {'query': 'nebula', 'limit': 0},
                         {'query': 'nebula', 'limit': 1001},
                         {'query': 'nebula', 'scan_limit': 0},
                         {'query': 'nebula', 'scan_limit': 1001},
                         {'query': 'nebula', 'scan_limit': 1, 'limit': 2},
                         {'query': 'nebula', 'limit': True},
                         {'query': 'nebula', 'limit': 1.0},
                         {'query': 'nebula', 'limit': '1'},
                         {'query': 'nebula', 'scan_limit': True, 'limit': 1},
                         {'query': 'nebula', 'scan_limit': 1.0, 'limit': 1},
                         {'query': 'nebula', 'scan_limit': '1', 'limit': 1},
                         {'query': 'nebula', 'prefetch': 'false'},
                         {'query': 'nebula', 'prefetch': 0},
                         {'query': 'nebula', 'as_of': 'SENSITIVE_MARKER'}):
                with self.subTest(args={k: str(v)[:30] for k, v in args.items()}):
                    response = await self.harness.rpc(client, 'memory_retrieval_diagnostics', args, actor='admin')
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(response.json()['result']['isError'], response.text)
                    # Validation may name a field, but must not echo a query/value.
                    self.assert_safe(response.json())
            response = await self.harness.rpc(client, 'memory_retrieval_diagnostics',
                {'query': 'nebula', 'scan_limit': 1000, 'limit': 1000}, actor='admin')
            self.assertFalse(response.json()['result'].get('isError', False), response.text)
            self.assert_safe(response.json())
        asyncio.run(self.harness.with_app(exercise))
        self.assert_safe(self.store.audit_list(operation='retrieval_diagnostics'))


if __name__ == '__main__':
    unittest.main()
