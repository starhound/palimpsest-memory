"""#51: actual MCP callables and ASGI transport, disposable synthetic credentials only."""
import asyncio
from contextlib import ExitStack
import inspect
import json
import runpy
import unittest
from unittest.mock import patch

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from adapters import palimpsest_mcp as mcp
from adapters import palimpsest_mcp_http as transport
from contracts.operations import REGISTRY
from evaluation.offline import ACTOR, fixture_service, isolated_environment, remember


class McpAuthorizationFinishTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(isolated_environment())
        self.service = self.stack.enter_context(fixture_service())
        self.stack.enter_context(patch.object(mcp, '_service', None))
        self.stack.enter_context(patch.object(mcp.mcp, '_session_manager', None))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'stateless_http', False))
        self.stack.enter_context(patch.object(mcp.mcp.settings, 'json_response', False))
        self.credentials = {}
        for name, role, workspace in (('reader', 'agent', ACTOR.workspace),
                                      ('writer', 'read-write', ACTOR.workspace),
                                      ('admin', 'admin', ACTOR.workspace),
                                      ('foreign', 'admin', 'foreign-workspace')):
            self.credentials[name] = self.service.security.provision(
                name, 'synthetic', workspace, role, token='synthetic-' + name)

    async def rpc(self, client, tool, arguments=None, actor='reader', headers=None):
        return await client.post('/mcp', json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': tool, 'arguments': arguments or {}}}, headers={
                'Authorization': 'Bearer synthetic-' + actor,
                'Accept': 'application/json, text/event-stream',
                'MCP-Protocol-Version': '2025-03-26', **(headers or {})})

    async def with_app(self, exercise):
        app = transport.create_app(self.service)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://localhost:8000') as client:
                await exercise(client)

    @staticmethod
    def routing_result(operation, *args, **kwargs):
        # These controls stop at dispatch: match the canonical list contract
        # so output validation cannot prevent the auth assertions from running.
        if operation in {'bsc_query_association', 'bsc_query_sequence'}:
            return []
        return {}

    async def tool_cases(self):
        """Valid typed routing controls, not successful backend-operation fixtures."""
        def sample(schema):
            if 'anyOf' in schema:
                return sample(next(s for s in schema['anyOf'] if s.get('type') != 'null'))
            if 'const' in schema:
                return schema['const']
            if 'enum' in schema:
                return schema['enum'][0]
            if schema.get('pattern') == '^[0-9a-f]{64}$':
                return 'a' * 64
            kind = schema.get('type')
            if kind == 'string':
                value = 'synthetic'
                minimum = schema.get('minLength', 0)
                maximum = schema.get('maxLength', max(len(value), minimum))
                return (value + 's' * max(0, minimum - len(value)))[:maximum]
            if kind == 'array':
                return [sample(schema['items']) for _ in range(schema.get('minItems', 0))]
            return {'string': 'synthetic', 'integer': 1, 'number': 0.5,
                    'boolean': False, 'array': [], 'object': {}}.get(kind, 'synthetic')

        cases = []
        for tool in await mcp.mcp.list_tools():
            args = {name: sample(tool.inputSchema['properties'][name])
                    for name in tool.inputSchema.get('required', [])}
            operations = []

            class RecordingService:
                def dispatch(_, operation, arguments):
                    operations.append(operation)
                    return self.routing_result(operation, arguments)

            with patch.object(mcp, '_service', RecordingService()):
                await mcp.mcp.call_tool(tool.name, args)
            self.assertTrue(operations, tool.name)
            self.assertTrue(all(operation in REGISTRY for operation in operations), tool.name)
            cases.append((tool, args, operations))
        return cases

    def test_loopback_never_grants_authority_and_bad_credentials_do_not_dispatch(self):
        async def exercise(client):
            for method in ('GET', 'POST', 'DELETE'):
                for headers in ({}, {'Authorization': 'Bearer invalid'},
                                {'Authorization': 'Basic synthetic-admin'},
                                {'Authorization': 'Bearer synthetic-foreign'}):
                    with self.subTest(method=method, headers=headers):
                        with patch.object(self.service, 'dispatch', wraps=self.service.dispatch) as dispatch:
                            response = await client.request(method, '/mcp', headers=headers)
                            self.assertEqual(response.status_code, 401, response.text)
                            self.assertIn('Bearer', response.headers['www-authenticate'])
                            dispatch.assert_not_called()
            response = await self.rpc(client, 'memory_health', headers={
                'X-Palimpsest-Workspace': 'forged', 'X-Forwarded-For': '127.0.0.1'})
            self.assertEqual(response.status_code, 403)
        asyncio.run(self.with_app(exercise))

    def test_real_http_read_write_admin_and_public_expansion_signatures(self):
        async def exercise(client):
            response = await self.rpc(client, 'memory_health')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()['result'].get('isError', False))
            for tool, args in (('memory_remember', {'content': 'Cedar gateway owner is Mira', 'source': 'synthetic'}),
                               ('memory_retrieval_attribution', {'query': 'Cedar gateway'}),
                               ('memory_context_packet', {'query': 'Cedar gateway'}),
                               ('memory_audit_checkpoint', {}),
                               ('memory_retrieval_diagnostics', {})):
                with self.subTest(tool=tool):
                    denied = await self.rpc(client, tool, args)
                    self.assertTrue(denied.json()['result']['isError'], denied.text)
            written = await self.rpc(client, 'memory_remember', {
                'content': 'Cedar gateway owner is Mira', 'source': 'synthetic'}, actor='writer')
            self.assertFalse(written.json()['result'].get('isError', False), written.text)
            row = json.loads(written.json()['result']['content'][0]['text'])
            with self.service.store._connection() as db:
                saved = db.execute('SELECT content,owner_agent,owner_deployment,namespace,workspace '
                                   'FROM memories WHERE id=?', (row['id'],)).fetchone()
            self.assertEqual(tuple(saved), ('Cedar gateway owner is Mira', 'writer', 'synthetic',
                                           self.service.store.namespace, ACTOR.workspace))
            for tool in ('memory_retrieval_attribution', 'memory_context_packet'):
                success = await self.rpc(client, tool, {'query': 'Cedar gateway'}, actor='writer')
                self.assertFalse(success.json()['result'].get('isError', False), success.text)
            diagnostic = await self.rpc(client, 'memory_retrieval_diagnostics', actor='admin')
            self.assertFalse(diagnostic.json()['result'].get('isError', False), diagnostic.text)
            for tool in ('memory_retrieval_attribution', 'memory_context_packet'):
                signature = inspect.signature(getattr(mcp, tool))
                self.assertIn('expansion_policy', signature.parameters)
                self.assertIn('negative', signature.parameters)
                self.assertIn('as_of', signature.parameters)
                self.assertIn('prefetch', signature.parameters)
        asyncio.run(self.with_app(exercise))

    def test_protocol_initialization_tool_listing_and_duplicate_bearer_refusal(self):
        async def exercise(client):
            headers = {'Authorization': 'Bearer synthetic-reader',
                       'Accept': 'application/json, text/event-stream'}
            initialized = await client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                    'protocolVersion': '2025-03-26', 'capabilities': {},
                    'clientInfo': {'name': 'synthetic-authorization', 'version': '1'}}})
            self.assertEqual(initialized.status_code, 200, initialized.text)
            self.assertIn('serverInfo', initialized.json()['result'])
            self.assertNotIn('mcp-session-id', initialized.headers)
            listed = await client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
            tools = listed.json()['result']['tools']
            self.assertEqual({tool['name'] for tool in tools},
                             {tool.name for tool in await mcp.mcp.list_tools()})
            self.assertTrue(all(tool['inputSchema']['additionalProperties'] is False for tool in tools))
            duplicate = await client.post('/mcp', headers=[
                ('Authorization', 'Bearer synthetic-reader'),
                ('Authorization', 'Bearer synthetic-admin')], json={})
            self.assertEqual(duplicate.status_code, 401)
            lowercase = await self.rpc(client, 'memory_health', headers={
                'Authorization': 'bearer synthetic-reader'})
            self.assertFalse(lowercase.json()['result'].get('isError', False), lowercase.text)
        asyncio.run(self.with_app(exercise))

    def test_revocation_and_role_changes_are_rechecked_per_request_and_dispatch(self):
        async def exercise(client):
            admin = self.service.security.authenticate('synthetic-admin')
            response = await self.rpc(client, 'memory_health', actor='writer')
            self.assertFalse(response.json()['result'].get('isError', False))
            with self.service.store._connection(write=True) as db:
                db.execute("UPDATE principals SET role='agent' WHERE id=?",
                           (self.credentials['writer']['principal_id'],))
            denied = await self.rpc(client, 'memory_remember', {'content': 'no', 'source': 'synthetic'}, actor='writer')
            self.assertTrue(denied.json()['result']['isError'])
            self.service.security.revoke(self.credentials['writer']['credential_id'], actor=admin)
            self.assertEqual((await self.rpc(client, 'memory_health', actor='writer')).status_code, 401)
        asyncio.run(self.with_app(exercise))

    def test_actual_mcp_call_rejects_scope_instead_of_silently_ignoring_it(self):
        async def exercise():
            for tool, args, _ in await self.tool_cases():
                self.assertFalse(tool.inputSchema.get('additionalProperties', True), tool.name)
                for field in ('principal', 'namespace', 'workspace', 'agent', 'deployment',
                              'owner_agent', 'owner_deployment', 'database', 'endpoint', 'profile'):
                    with self.subTest(tool=tool.name, field=field):
                        with self.assertRaises(ToolError):
                            await mcp.mcp.call_tool(tool.name, dict(args, **{field: 'forged'}))
        asyncio.run(exercise())

    def test_generated_every_exposed_tool_role_gate_via_actual_http_callable(self):
        async def exercise(client):
            cases = await self.tool_cases()
            for tool, args, operations in cases:
                for actor, allowed in (
                        ('reader', all(REGISTRY[op].permission == 'read' for op in operations)),
                        ('writer', all(REGISTRY[op].permission in {'read', 'write'} for op in operations)),
                        ('admin', True)):
                    # Stop at the real Service entry point: no index/backfill,
                    # file maintenance or upstream/paid operation is executed.
                    with self.subTest(tool=tool.name, actor=actor):
                        with patch.object(self.service, 'dispatch', side_effect=self.routing_result) as dispatch:
                            response = await self.rpc(client, tool.name, args, actor=actor)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(not response.json()['result'].get('isError', False), allowed, response.text)
                        self.assertEqual(dispatch.call_count, len(operations) if allowed else 0)
                        if allowed and tool.name in {
                                'memory_bsc_query_association', 'memory_bsc_query_sequence'}:
                            result = response.json()['result']
                            self.assertEqual(result['structuredContent'], {'results': []})
                            self.assertEqual(len(result['content']), 1)
                            self.assertEqual(json.loads(result['content'][0]['text']), {'results': []})
                        for call in dispatch.call_args_list:
                            principal = call.kwargs['principal']
                            self.assertEqual(principal.agent, actor)
                            self.assertEqual(principal.workspace, ACTOR.workspace)
                            self.assertEqual(principal.credential_id, self.credentials[actor]['credential_id'])
        asyncio.run(self.with_app(exercise))

    def test_network_scope_and_visibility_temporal_boundaries_use_real_backend(self):
        visible = remember(self.service, 'Cedar gateway owner is Mira', visibility='workspace')
        owned = remember(self.service, 'Cedar gateway owner is Reader', visibility='private')
        deployment = remember(self.service, 'Cedar gateway owner is DEPLOYMENT_SENTINEL', visibility='private')
        with self.service.store._connection(write=True) as db:
            db.execute('UPDATE memories SET owner_agent=?, owner_deployment=? WHERE id=?',
                       ('reader', 'synthetic', owned['id']))
            db.execute('UPDATE memories SET owner_agent=?, owner_deployment=? WHERE id=?',
                       ('reader', 'other-deployment', deployment['id']))
        for visibility in ('agent', 'private'):
            remember(self.service, 'Cedar gateway owner is HIDDEN_SENTINEL', visibility=visibility)
        for field in ('namespace', 'workspace'):
            foreign = remember(self.service, 'Cedar gateway owner is SCOPE_SENTINEL')
            with self.service.store._connection(write=True) as db:
                db.execute(f'UPDATE memories SET {field}=? WHERE id=?', ('other', foreign['id']))
        future = remember(self.service, 'Cedar gateway owner is FUTURE_SENTINEL')
        expired = remember(self.service, 'Cedar gateway owner is EXPIRED_SENTINEL')
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_valid='2999-01-01T00:00:00Z' WHERE id=?", (future['id'],))
            db.execute("UPDATE memories SET t_invalid='2001-01-01T00:00:00Z' WHERE id=?", (expired['id'],))

        async def exercise(client):
            for tool in ('memory_search', 'memory_search_hybrid', 'memory_embedding_search', 'memory_search_page'):
                response = await self.rpc(client, tool, {'query': 'Cedar gateway owner', 'limit': 20})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()['result']
                self.assertFalse(result.get('isError', False), response.text)
                content = json.loads(''.join(block['text'] for block in result['content']
                                             if block['type'] == 'text'))
                self.assertEqual({r['id'] for r in content['results']}, {visible['id'], owned['id']}, response.text)
                self.assertNotIn('SENTINEL', response.text)
            # Forged fields are refused on the actual JSON-RPC boundary, with
            # valid required arguments so rejection is not vacuous.
            for field in ('principal', 'namespace', 'workspace', 'owner_agent', 'owner_deployment'):
                with patch.object(self.service, 'dispatch', wraps=self.service.dispatch) as dispatch:
                    response = await self.rpc(client, 'memory_search', {
                        'query': 'Cedar gateway owner', field: 'forged'})
                    self.assertTrue(response.json()['result']['isError'])
                    dispatch.assert_not_called()
            for policy in ('relationship_policy', 'typo_policy', 'normalization_policy',
                           'diversity_policy', 'expansion_policy'):
                response = await self.rpc(client, 'memory_search', {
                    'query': 'Cedar gateway owner', policy: {'principal': 'forged'}})
                self.assertTrue(response.json()['result']['isError'], response.text)
                self.assertNotIn('SENTINEL', response.text)
        asyncio.run(self.with_app(exercise))

    def test_concurrent_bearers_do_not_share_request_authority(self):
        def observe(operation, args, *, principal):
            return {'agent': principal.agent, 'credential_id': principal.credential_id}

        async def exercise(client):
            with patch.object(self.service, 'dispatch', side_effect=observe):
                responses = await asyncio.gather(*(
                    self.rpc(client, 'memory_health', actor=actor) for actor in ('admin', 'reader')))
            for actor, response in zip(('admin', 'reader'), responses):
                result = response.json()['result']
                self.assertFalse(result.get('isError', False), response.text)
                content = json.loads(result['content'][0]['text'])
                self.assertEqual(content, {'agent': actor,
                    'credential_id': self.credentials[actor]['credential_id']})
            self.assertIsNone(transport._request_authorization.get())
        asyncio.run(self.with_app(exercise))

    def test_revocation_between_dispatches_of_one_tool_stops_second_dispatch(self):
        admin = self.service.security.authenticate('synthetic-admin')

        def revoke_on_first_dispatch(operation, args, *, principal):
            self.service.security.revoke(principal.credential_id, actor=admin)
            return {}

        async def exercise(client):
            with patch.object(self.service, 'dispatch', side_effect=revoke_on_first_dispatch) as dispatch:
                response = await self.rpc(client, 'memory_canary_status')
            self.assertTrue(response.json()['result']['isError'], response.text)
            self.assertEqual(dispatch.call_count, 1)
            self.assertEqual((await self.rpc(client, 'memory_health')).status_code, 401)
        asyncio.run(self.with_app(exercise))

    def test_stateful_manager_is_refused_instead_of_retaining_initial_authority(self):
        mcp.mcp.streamable_http_app()
        self.assertFalse(mcp.mcp.session_manager.stateless)
        with self.assertRaisesRegex(RuntimeError, 'stateless'):
            transport.create_app(self.service)

    def test_main_entry_point_runs_only_the_authenticated_asgi_app(self):
        with patch('sys.argv', ['palimpsest-mcp-http', '--db', str(self.service.store._path),
                               '--namespace', self.service.store.namespace,
                               '--workspace', ACTOR.workspace, '--port', '15301']), \
                patch.object(transport.Service, 'open_database', return_value=self.service) as opened, \
                patch('palimpsest.source_refresh.start_source_refresh') as scheduler, \
                patch('uvicorn.run') as run:
            transport.main()
        opened.assert_called_once_with(
            str(self.service.store._path), namespace=self.service.store.namespace,
            workspace=ACTOR.workspace, require_principal=True,
        )
        scheduler.assert_called_once_with(self.service)
        app = run.call_args.args[0]
        self.assertTrue(any(m.cls is transport.RegistryAuthMiddleware for m in app.user_middleware))
        options = run.call_args.kwargs
        self.assertEqual(options['host'], '127.0.0.1')
        self.assertEqual(options['port'], 15301)
        self.assertEqual(options['limit_concurrency'], 34)
        self.assertEqual(options['http'].__name__, 'BoundedHTTPProtocol')

    def test_direct_stdio_script_registers_trailing_tools_before_run(self):
        observed = []

        def capture(server):
            observed.extend(tool.name for tool in asyncio.run(server.list_tools()))

        with patch('sys.argv', ['palimpsest-mcp', '--db', str(self.service.store._path),
                               '--namespace', self.service.store.namespace,
                               '--workspace', ACTOR.workspace]), \
                patch('palimpsest.store.Store', return_value=self.service.store), \
                patch('palimpsest.service.Service', return_value=self.service), \
                patch('mcp.server.fastmcp.FastMCP.run', capture):
            runpy.run_path(mcp.__file__, run_name='__main__')
        self.assertEqual(set(observed), {tool.name for tool in asyncio.run(mcp.mcp.list_tools())})
        self.assertIn('memory_conflict_resolve', observed)
        self.assertIn('memory_provenance_repair', observed)

    def test_network_service_cannot_fall_back_to_principal_free_local_authority(self):
        transport.create_app(self.service)
        for name, args in (('memory_health', {}),
                           ('memory_remember', {'content': 'no', 'source': 'synthetic'}),
                           ('memory_audit_checkpoint', {})):
            with self.subTest(tool=name), self.assertRaises(PermissionError):
                getattr(mcp, name)(**args)
        # Stdio remains explicitly trusted-local, not an authenticated network path.
        with patch.object(mcp, '_service', self.service):
            self.service.require_principal = False
            self.assertIsInstance(mcp.memory_health(), dict)
            with self.assertRaises(PermissionError):
                mcp.memory_retrieval_diagnostics()


if __name__ == '__main__':
    unittest.main()
