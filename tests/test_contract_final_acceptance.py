"""Original #36/#51 acceptance after #133; synthetic, socket-blocked only.

Expected failures are unresolved original acceptance, NOT implemented fixes.
They become unexpected successes when fixed and must then lose the decorator.
Only the Hermes host base is stubbed; provider RPC bytes reach the real ASGI app.
"""
import asyncio
from contextlib import ExitStack, redirect_stdout
import io
import json
import sys
import unittest
from unittest.mock import patch
import urllib.error

try:
    import httpx
    from adapters import palimpsest_mcp as mcp
    from adapters import palimpsest_mcp_http as transport
except ModuleNotFoundError as exc:
    if exc.name not in {'mcp', 'httpx'}:
        raise
    mcp = None

from adapters.contract_parity import check_mcp_type_parity
from contracts.operations import REGISTRY
from evaluation.offline import ACTOR, fixture_service, isolated_environment
from palimpsest import cli
from palimpsest.service import Service
from tests.test_hermes_provider_isolation import load_provider


@unittest.skipIf(mcp is None, 'MCP extra not installed')
class FinalContractAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.stack.enter_context(patch.object(mcp, '_service', None))
        self.stack.enter_context(patch.object(mcp.mcp, '_session_manager', None))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'stateless_http', False))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'json_response', False))

    def lexical_tool(self):
        return next(tool for tool in asyncio.run(mcp.mcp.list_tools())
                    if tool.name == 'memory_search')

    def test_real_lexical_backend_limit_boundary_controls(self):
        for limit in (1, 1000):
            with self.subTest(limit=limit):
                result = self.service.dispatch('search', {'query': 'synthetic', 'limit': limit},
                                               principal=ACTOR)
                self.assertEqual(result['results'], [])
        for limit in (0, 1001):
            with self.subTest(limit=limit), self.assertRaisesRegex(
                    ValueError, 'limit must be between 1 and 1000'):
                self.service.dispatch('search', {'query': 'synthetic', 'limit': limit},
                                      principal=ACTOR)
        with self.assertRaisesRegex(ValueError, 'max_hops must be an integer between 0 and 3'):
            self.service.dispatch('search', {'query': 'synthetic',
                                            'relationship_policy': {'max_hops': 4}},
                                  principal=ACTOR)

    def test_original_36_lexical_schema_declares_actual_backend_bounds(self):
        limit = self.lexical_tool().inputSchema['properties']['limit']
        self.assertEqual((limit.get('minimum'), limit.get('maximum')), (1, 1000))

    def test_original_36_lexical_policy_declares_actual_backend_bounds(self):
        policy = self.lexical_tool().inputSchema['properties']['relationship_policy']
        nonnull = next(node for node in policy['anyOf'] if node.get('type') == 'object')
        self.assertIs(nonnull.get('additionalProperties'), False)
        self.assertEqual(nonnull['properties']['max_hops']['maximum'], 3)

    def test_original_36_drift_gate_detects_mutated_lexical_bounds(self):
        tool = self.lexical_tool()
        tool.inputSchema['properties']['limit'].update(minimum=0, maximum=1001)
        report = check_mcp_type_parity([tool], REGISTRY)
        self.assertFalse(report.ok, report)
        self.assertEqual(report.undocumented_gaps['memory_search']['limit'], {
            'minimum': (0, 1), 'maximum': (1001, 1000)})

    def test_lexical_flags_schema_and_forwarding_preserve_backend_defaults(self):
        props = self.lexical_tool().inputSchema['properties']
        for field, default in (('prefetch', False), ('resolve', True)):
            self.assertEqual(props[field]['type'], 'boolean')
            self.assertIs(props[field]['default'], default)
        with patch.object(mcp, 'get_service') as service:
            service.return_value.dispatch.return_value = {'results': []}
            asyncio.run(mcp.mcp.call_tool('memory_search', {'query': 'synthetic'}))
            service.return_value.dispatch.assert_called_once_with('search', {
                'query': 'synthetic', 'limit': 5, 'prefetch': False, 'resolve': True})
            for prefetch in (False, True):
                for resolve in (False, True):
                    asyncio.run(mcp.mcp.call_tool('memory_search', {
                        'query': 'synthetic', 'prefetch': prefetch, 'resolve': resolve}))
                    service.return_value.dispatch.assert_called_with('search', {
                        'query': 'synthetic', 'limit': 5,
                        'prefetch': prefetch, 'resolve': resolve})

    def test_lexical_flag_metadata_removal_and_type_drift_are_detected(self):
        for field in ('prefetch', 'resolve'):
            for missing in (False, True):
                with self.subTest(field=field, missing=missing):
                    tool = self.lexical_tool()
                    if missing:
                        del tool.inputSchema['properties'][field]
                    else:
                        tool.inputSchema['properties'][field]['type'] = 'string'
                    report = check_mcp_type_parity([tool], REGISTRY)
                    self.assertFalse(report.ok, report)
                    self.assertIn('field' if missing else 'type',
                                  report.undocumented_gaps['memory_search'][field])

    def test_lexical_boundary_admission_happens_before_dispatch(self):
        with patch.object(mcp, 'get_service') as service:
            for arguments in ({'query': 'synthetic', 'limit': 0},
                              {'query': 'synthetic', 'limit': 1001},
                              {'query': 'synthetic', 'relationship_policy': {'max_hops': 4}}):
                with self.subTest(arguments=arguments), self.assertRaises(mcp.ToolError):
                    asyncio.run(mcp.mcp.call_tool('memory_search', arguments))
            service.assert_not_called()

    def test_real_lexical_mcp_flags_and_boundary_limits(self):
        service = self.service

        class BoundService:
            def dispatch(_, operation, arguments):
                return service.dispatch(operation, arguments, principal=ACTOR)

        with patch.object(mcp, 'get_service', return_value=BoundService()), \
                patch.object(self.service.store, 'search', wraps=self.service.store.search) as search:
            for limit in (1, 1000):
                for prefetch, resolve in ((False, True), (True, False)):
                    with self.subTest(limit=limit, prefetch=prefetch, resolve=resolve):
                        result = asyncio.run(mcp.mcp.call_tool('memory_search', {
                            'query': 'synthetic', 'limit': limit,
                            'prefetch': prefetch, 'resolve': resolve}))
                        self.assertEqual(json.loads(result[0].text)['results'], [])
                        self.assertEqual(search.call_args.kwargs['limit'], limit)
                        self.assertIs(search.call_args.kwargs['prefetch'], prefetch)
                        self.assertIs(search.call_args.kwargs['resolve'], resolve)

    def test_cli_main_trust_boundary_is_operator_scope_not_a_bearer_principal(self):
        observed = []
        dispatch = Service.dispatch

        def record(service, operation, arguments, principal=None):
            observed.append((operation, principal, service.require_principal))
            return dispatch(service, operation, arguments, principal=principal)

        argv = ['palimpsest', '--db', str(self.service.store._path),
                '--namespace', self.service.store.namespace, '--workspace', ACTOR.workspace,
                'health']
        output = io.StringIO()
        # Reuse only the disposable initialized Store; real parser/main/Service/health.
        with patch.object(sys, 'argv', argv), \
                patch.object(Service, 'open_database', return_value=Service(self.service.store, require_principal=False)) as opened, \
                patch.object(Service, 'dispatch', record), redirect_stdout(output):
            cli.main()
        opened.assert_called_once_with(str(self.service.store._path),
                                      namespace=self.service.store.namespace,
                                      workspace=ACTOR.workspace, force_read_only=False)
        self.assertEqual(observed, [('health', None, False)])
        self.assertIsInstance(json.loads(output.getvalue()), dict)

    def test_original_51_actual_provider_can_read_authenticated_mcp(self):
        self.service.security.provision('final-reader', 'synthetic', ACTOR.workspace,
                                        'agent', token='synthetic-final-reader')
        # Restore host module table immediately; no real Hermes loader claim.
        with patch.dict(sys.modules):
            module = load_provider()
        # Server-configured bearer only; token comes from env secret, not caller identity.
        import os as _os
        _os.environ['PALIMPSEST_TOKEN'] = 'synthetic-final-reader'
        try:
            provider = module.PalimpsestProvider()
        finally:
            _os.environ.pop('PALIMPSEST_TOKEN', None)
        app = transport.create_app(self.service)
        exchanges = []

        async def exercise():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url=provider.base) as client:
                    # Non-vacuous control: same real endpoint accepts a provisioned bearer.
                    control = await client.post(provider.base, json={
                        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                        'params': {'name': 'memory_health', 'arguments': {}}}, headers={
                            'Authorization': 'Bearer synthetic-final-reader',
                            'Accept': 'application/json, text/event-stream'})
                    self.assertEqual(control.status_code, 200, control.text)
                    self.assertFalse(control.json()['result'].get('isError', False), control.text)
                    loop = asyncio.get_running_loop()

                    def urlopen(request, timeout):
                        # Transport seam only: forward unmodified provider request bytes/headers.
                        response = asyncio.run_coroutine_threadsafe(client.request(
                            request.get_method(), request.full_url, content=request.data,
                            headers=dict(request.header_items())), loop).result(timeout=timeout)
                        exchanges.append((dict(request.header_items()), response.status_code))
                        if response.status_code >= 400:
                            raise urllib.error.HTTPError(request.full_url, response.status_code,
                                                         response.reason_phrase, response.headers,
                                                         io.BytesIO(response.content))
                        body = io.BytesIO(response.content)
                        body.headers = response.headers
                        return body

                    with patch.object(module.urllib.request, 'urlopen', side_effect=urlopen):
                        result = json.loads(await asyncio.to_thread(
                            provider.handle_tool_call, 'memory_health', {}))
                    self.assertTrue(exchanges)
                    self.assertNotIn('error', result,
                                     f'provider requests/statuses={exchanges}; result={result}')

        asyncio.run(exercise())


if __name__ == '__main__':
    unittest.main()
