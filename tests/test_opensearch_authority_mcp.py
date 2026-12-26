import json
import threading
import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.response import addinfourl

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class NativeMcpTests(unittest.TestCase):
    def test_paging_client_mixed_version_contract(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route

        from palimpsest.authority_client import AuthorityClient, AuthorityClientError

        url = 'http://127.0.0.1:15301/mcp'
        read, write = 'r' * 32, 'w' * 32
        tool = 'memory_search_hybrid_page'
        args = {'query': 'synthetic', 'limit': 20, 'cursor': None, 'negative': None}
        ordinary_page = {'results': [{'content': 'ordinary result'}], 'next_cursor': None}
        status = {'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                  'authoritative': True, 'namespace': 'vm', 'workspace': 'default',
                  'embedding_dimension': 8, 'credential_role': 'read'}
        health_call = ('memory_health', {})
        missing = object()
        cases = (
            ('omitted option', {}, {}, {}, False, (health_call, (tool, args))),
            ('false option', {'prefetch': False}, {}, {}, False, (health_call, (tool, args))),
            *((f'capability {"absent" if capability is missing else repr(capability)}', {'prefetch': True},
               {} if capability is missing else {'search_hybrid_page_prefetch': capability},
               {}, True, (health_call,)) for capability in (missing, False, None, 1, 'true')),
            ('wrong credential role', {'prefetch': True},
             {'search_hybrid_page_prefetch': True, 'credential_role': 'write'}, {}, True, (health_call,)),
            *((f'confirmation {"absent" if confirmation is missing else repr(confirmation)}',
               {'prefetch': True}, {'search_hybrid_page_prefetch': True},
               {} if confirmation is missing else {'prefetch_applied': confirmation}, True,
               (health_call, (tool, {**args, 'prefetch': True})))
              for confirmation in (missing, False, None, 1, 'true')),
        )
        for label, options, health_extra, page_extra, refused, expected in cases:
            with self.subTest(case=label):
                calls = []

                async def rpc(request, *, calls=calls, health_extra=health_extra, page_extra=page_extra):
                    message = await request.json()
                    name = message['params']['name']
                    arguments = message['params']['arguments']
                    calls.append((request.headers['authorization'], name, arguments))
                    if name == 'memory_health':
                        result = {'structuredContent': {**status, **health_extra}}
                    elif name == tool and (arguments == args or health_extra.get('search_hybrid_page_prefetch') is True):
                        # A legacy handler can ignore unknown arguments and return an ordinary success.
                        result = {'structuredContent': {**ordinary_page, **page_extra}}
                    else:
                        result = {'isError': True}
                    return JSONResponse({'jsonrpc': '2.0', 'id': message['id'], 'result': result})

                client = AuthorityClient(url, 'vm', 'default', read, write)
                with TestClient(Starlette(routes=[Route('/mcp', rpc, methods=['POST'])])) as transport:
                    def open_in_process(request, *, timeout):
                        response = transport.post(request.full_url, headers=dict(request.header_items()),
                                                  content=request.data)
                        headers = Message()
                        headers['Content-Type'] = response.headers['content-type']
                        return addinfourl(BytesIO(response.content), headers, url, response.status_code)

                    def page_request(*, client=client, options=options):
                        if 'prefetch' in options:
                            return client.search_hybrid_page('synthetic', prefetch=options['prefetch'])
                        return client.search_hybrid_page('synthetic')

                    with patch.object(client._opener, 'open', side_effect=open_in_process):
                        if refused:
                            with self.assertRaises(AuthorityClientError):
                                page_request()
                        else:
                            self.assertEqual(page_request(), ordinary_page)
                self.assertEqual(calls, [('Bearer ' + read, name, arguments) for name, arguments in expected])

    def test_native_paging_prefetch_on_wire(self):
        from adapters.opensearch_credential_integration import (
            OpenSearchAuthorityCredentialAdapter,
        )
        from palimpsest.authority_client import (
            AuthorityClient,
            AuthorityClientError,
            AuthorityCursorError,
        )
        from palimpsest.security import AuthenticationError, Principal
        from tests.test_opensearch_retrieval_controls import (
            QUERY,
            TEXTS,
            BoundedFixture,
        )

        read, other, write = 'r' * 32, 's' * 32, 'w' * 32
        url = 'http://127.0.0.1:15301/mcp'
        tool = 'memory_search_hybrid_page'

        class Registry:
            namespace, workspace = 'vm', 'default'

            def authenticate(self, token, workspace=None):
                if workspace != self.workspace or token not in (read, other, write):
                    raise AuthenticationError('unauthorized')
                return Principal('actor', 'agent', 'deployment', self.workspace,
                                 'read-write' if token == write else 'agent', token)

        store = OpenSearchAuthority(BoundedFixture(), Embeddings(), 'vm', 'default', operational=True)
        store.initialize()
        for text in TEXTS:
            store.remember(text, 'synthetic')
        store.remember(f'{QUERY} cabinet', 'synthetic', category='operational')
        app = create_authority_app(store, OpenSearchAuthorityCredentialAdapter(Registry()))
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url=url, client=('127.0.0.1', 12345)) as transport:
            def rpc(method, params, token=read):
                response = transport.post(url, headers={'Accept': 'application/json, text/event-stream',
                                          'Authorization': 'Bearer ' + token}, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()['result']

            def call(token=read, **options):
                return rpc('tools/call', {'name': tool, 'arguments': {'query': QUERY, **options}}, token)

            def assert_cursor_refused(result):
                self.assertEqual(result, {
                    'isError': True,
                    'content': [{'type': 'text', 'text':
                                 'Discard previous pages and explicitly restart the search without a cursor.'}],
                    'structuredContent': {'error': {'code': 'cursor_invalid', 'restart': {
                        'version': 'cursor-restart-v1', 'action': 'restart_search',
                        'discard_previous_results': True, 'automatic_retry': False,
                    }}},
                })

            ordinary = call()['structuredContent']
            self.assertEqual(ordinary['snapshot_result_count'], 4)
            self.assertNotIn('prefetch_applied', ordinary)
            health_result = rpc('tools/call', {'name': 'memory_health', 'arguments': {}})
            health = (health_result['structuredContent'] if 'structuredContent' in health_result
                      else json.loads(health_result['content'][0]['text']))
            self.assertIs(health.get('protected_review'), False)  # absence refuses unattended maintenance
            self.assertIs(health.get('search_hybrid_page_prefetch'), True)
            first = call(limit=1, negative=['copper'], prefetch=True)
            self.assertFalse(first.get('isError'), first)
            page = first['structuredContent']
            self.assertIs(page.get('prefetch_applied'), True)
            self.assertEqual(page['snapshot_result_count'], 2)
            opts = {'limit': 1, 'negative': ['copper'], 'cursor': page['next_cursor']}
            self.assertIsNotNone(opts['cursor'])
            schema = next(t['inputSchema'] for t in rpc('tools/list', {})['tools'] if t['name'] == tool)
            self.assertEqual(schema['properties']['prefetch']['type'], 'boolean')
            self.assertIs(schema['properties']['prefetch']['default'], False)
            self.assertEqual(call(prefetch=False)['structuredContent']['snapshot_result_count'], 4)
            with patch.object(store, '_search_chunk', side_effect=AssertionError('no rerank')) as search:
                continued = call(**opts, prefetch=True)['structuredContent']
                self.assertEqual({row['content'] for row in page['results'] + continued['results']}, set(TEXTS[1:]))
                self.assertIsNone(continued['next_cursor'])
                assert_cursor_refused(call(**opts))
                assert_cursor_refused(call(**opts, prefetch=False))
                assert_cursor_refused(call(other, **opts, prefetch=True))
                for invalid in (0, 1, 'true', None):
                    failure = call(prefetch=invalid)
                    self.assertIs(failure['isError'], True)
                    self.assertNotIn('structuredContent', failure)
                search.assert_not_called()
            with patch.object(store, '_search_chunk', side_effect=RuntimeError('synthetic')) as search:
                self.assertTrue(call(prefetch=True)['isError'])
                search.assert_called_once_with(QUERY, 20, prefetch=True)

            calls = []

            def open_in_process(request, *, timeout):
                headers = dict(request.header_items())
                calls.append((headers['Authorization'], json.loads(request.data)['params']))
                response = transport.post(request.full_url, headers=headers, content=request.data)
                response_headers = Message()
                response_headers['Content-Type'] = response.headers['content-type']
                return addinfourl(BytesIO(response.content), response_headers, url, response.status_code)

            client = AuthorityClient(url, 'vm', 'default', read, write)
            wrong_scope = AuthorityClient(url, 'vm', 'other', read, write)
            with patch.object(client._opener, 'open', side_effect=open_in_process), patch.object(
                    wrong_scope._opener, 'open', side_effect=open_in_process):
                self.assertEqual(client.search_hybrid_page(QUERY, **opts, prefetch=True), continued)
                with self.assertRaisesRegex(AuthorityClientError, 'Prefetch must be boolean'):
                    client.search_hybrid_page(QUERY, prefetch='true')  # type: ignore[arg-type]
                with self.assertRaises(AuthorityClientError):
                    wrong_scope.search_hybrid_page(QUERY, **opts, prefetch=True)
            self.assertEqual(calls, [('Bearer ' + read, params) for params in (
                {'name': 'memory_health', 'arguments': {}},
                {'name': tool, 'arguments': {'query': QUERY, **opts, 'prefetch': True}},
                {'name': 'memory_health', 'arguments': {}},
            )])
            store.forget(page['results'][0]['id'], page['results'][0]['revision'])
            assert_cursor_refused(call(**opts, prefetch=True))
            calls.clear()
            with patch.object(client._opener, 'open', side_effect=open_in_process):
                with self.assertRaises(AuthorityCursorError) as refusal:
                    client.search_hybrid_page(QUERY, **opts, prefetch=True)
                self.assertIs(refusal.exception.restart['automatic_retry'], False)
                self.assertEqual(calls, [('Bearer ' + read, params) for params in (
                    {'name': 'memory_health', 'arguments': {}},
                    {'name': tool, 'arguments': {'query': QUERY, **opts, 'prefetch': True}},
                )])
                fresh = client.search_hybrid_page(QUERY, limit=1, negative=['copper'], prefetch=True)
                self.assertEqual(fresh['snapshot_result_count'], 1)

    def test_authority_client_selects_exact_retained_revision_in_scope(self):
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError

        url = 'http://127.0.0.1:15301/mcp'
        read, write = 'r' * 32, 'w' * 32
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        instant = '2026-01-01T00:00:00Z'
        ident = store.remember('Copper Orchid', 'initial', t_valid=instant)['id']
        store.correct(ident, 'Silver Orchid', 'corrected', 1, t_valid=instant)
        tool = 'memory_select_retained_revision'
        health = ('Bearer ' + read, {'name': 'memory_health', 'arguments': {}})
        select = ('Bearer ' + read, {'name': tool, 'arguments': {'id': ident, 'revision': 1}})

        for enabled, workspace in ((True, 'default'), (False, 'default'), (True, 'other')):
            with self.subTest(enabled=enabled, workspace=workspace):
                app = create_authority_app(store, AuthorityCredentials(read, write, 'default'),
                                           enable_exact_revision_metadata=enabled)
                client = AuthorityClient(url, 'vm', workspace, read, write)
                calls = []
                with TestClient(app, base_url=url, client=('127.0.0.1', 12345)) as transport:
                    def open_in_process(request, *, timeout, calls=calls):
                        headers = dict(request.header_items())
                        calls.append((headers['Authorization'], json.loads(request.data)['params']))
                        response = transport.post(request.full_url, headers=headers, content=request.data)
                        response_headers = Message()
                        response_headers['Content-Type'] = response.headers['content-type']
                        return addinfourl(BytesIO(response.content), response_headers, url, response.status_code)

                    with patch.object(client._opener, 'open', side_effect=open_in_process):
                        if enabled and workspace == 'default':
                            snapshot = client.select_retained_revision(ident, revision=1)
                            self.assertEqual(snapshot['id'], ident)
                            self.assertEqual(snapshot['revision'], 1)
                            self.assertEqual(snapshot['status'], 'superseded')
                            self.assertEqual(snapshot['source'], 'initial')
                            self.assertNotIn('content', snapshot)
                        else:
                            with self.assertRaises(AuthorityClientError):
                                client.select_retained_revision(ident, revision=1)
                    self.assertEqual(calls, [health, select] if workspace == 'default' else [health])

    def test_authority_client_sequence_recall_uses_native_schema_and_scope(self):
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError

        url = 'http://127.0.0.1:15301/mcp'
        read, write = 'r' * 32, 'w' * 32
        tool = 'memory_bsc_sequence_recall'
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        app = create_authority_app(store, AuthorityCredentials(read, write, 'default'))
        calls = []
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url=url, client=('127.0.0.1', 12345)) as transport:
            def open_in_process(request, *, timeout):
                headers = dict(request.header_items())
                calls.append((headers['Authorization'], json.loads(request.data)['params']))
                response = transport.post(request.full_url, headers=headers, content=request.data)
                response_headers = Message()
                response_headers['Content-Type'] = response.headers['content-type']
                return addinfourl(BytesIO(response.content), response_headers, url, response.status_code)

            client = AuthorityClient(url, 'vm', 'default', read, write)
            args = {'episode': 'Cedar', 'limit': 4, 'prefetch': True, 'from_position': 255}
            with patch.object(client._opener, 'open', side_effect=open_in_process):
                packet = client.bsc_sequence_recall(**args)
                self.assertEqual(calls, [
                    ('Bearer ' + read, {'name': 'memory_health', 'arguments': {}}),
                    ('Bearer ' + read, {'name': tool, 'arguments': args}),
                ])
                self.assertEqual(packet['retrieval_status'], 'insufficient_evidence')
                self.assertEqual(packet['results'], [])
                with self.assertRaises(AuthorityClientError):
                    client.bsc_sequence_recall('Cedar', from_position=True)
                with self.assertRaises(AuthorityClientError):
                    client.call(tool, {**args, 'workspace': 'other'})

            wrong_scope = AuthorityClient(url, 'vm', 'other', read)
            calls.clear()
            with patch.object(wrong_scope._opener, 'open', side_effect=open_in_process):
                with self.assertRaises(AuthorityClientError):
                    wrong_scope.bsc_sequence_recall('Cedar')
            self.assertEqual(calls, [('Bearer ' + read, {'name': 'memory_health', 'arguments': {}})])

    def test_authority_client_puts_sequence_only_on_opted_in_exact_scope(self):
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_literal_bsc import SearchFixture

        url = 'http://127.0.0.1:15301/mcp'
        read, write = 'r' * 32, 'w' * 32
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'vm', 'default')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, store)
        tool = 'memory_bsc_put_sequence'
        options = {'dimensions': 256, 'request_id': 'synthetic-sequence'}
        for enabled, workspace, token in ((False, 'default', write), (True, 'other', write),
                                          (True, 'default', None), (True, 'default', write)):
            with self.subTest(enabled=enabled, workspace=workspace, writable=token is not None):
                app = create_authority_app(store, AuthorityCredentials(read, write, 'default'),
                                           literal_bsc=bsc if enabled else None)
                client = AuthorityClient(url, 'vm', workspace, read, token)
                calls = []
                with TestClient(app, base_url=url, client=('127.0.0.1', 12345)) as transport:
                    def open_in_process(request, *, timeout, calls=calls):
                        headers = dict(request.header_items())
                        calls.append((headers['Authorization'], json.loads(request.data)['params']['name']))
                        response = transport.post(request.full_url, headers=headers, content=request.data)
                        response_headers = Message()
                        response_headers['Content-Type'] = response.headers['content-type']
                        return addinfourl(BytesIO(response.content), response_headers, url, response.status_code)

                    with patch.object(client._opener, 'open', side_effect=open_in_process):
                        if enabled and workspace == 'default' and token:
                            with self.assertRaises(AuthorityClientError):
                                client.bsc_put_sequence(['one'] * 257, **options)
                            self.assertEqual(repo.backend.docs, {})
                            record = client.bsc_put_sequence(['one', 'two'], **options)
                            replay = client.bsc_put_sequence(['one', 'two'], **options)
                            self.assertEqual(record['id'], replay['id'])
                            self.assertEqual(bsc.bsc_query_sequence(['one', 'two'], dimensions=256)[0]['id'],
                                             record['id'])
                            expected = ['memory_health', tool] * 3
                        else:
                            with self.assertRaises(AuthorityClientError):
                                client.bsc_put_sequence(['one', 'two'], **options)
                            self.assertEqual(repo.backend.docs, {})
                            expected = ([] if token is None else ['memory_health'] if enabled
                                        else ['memory_health', tool])
                    self.assertEqual(calls, [('Bearer ' + write, name) for name in expected])

    def test_authority_client_literal_association_uses_exact_scope_and_dedicated_roles(self):
        from palimpsest.authority_client import AuthorityClient, AuthorityClientError
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_literal_bsc import SearchFixture

        url = 'http://127.0.0.1:15301/mcp'
        read, write = 'r' * 32, 'w' * 32
        scope = ('vm', 'default')
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        store.initialize()
        repo = OpenSearchAggregate(SearchFixture(), *scope)
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, store)
        memory_id = store.remember('Copper has a synthetic color.', 'fixture')['id']
        options = {'role': 'fixture-role', 'dimensions': 256}
        expires_at = '2099-01-01T00:00:00Z'
        put = ('copper', 'color', 'red')
        query = ('copper', 'color', ['red'])
        health, put_tool, query_tool = ('memory_health', 'memory_bsc_put_association',
                                       'memory_bsc_query_association')
        cases = (
            ('disabled', False, scope, read, write,
             [(write, health), (write, put_tool), (read, health), (read, query_tool)]),
            ('wrong namespace', True, ('other', scope[1]), read, write, [(write, health), (read, health)]),
            ('wrong workspace', True, (scope[0], 'other'), read, write, [(write, health), (read, health)]),
            ('swapped roles', True, scope, write, read, [(read, health), (write, health)]),
            ('read only', True, scope, read, None, [(read, health), (read, query_tool)]),
            ('enabled', True, scope, read, write, [(write, health), (write, put_tool)] * 2
             + [(read, health), (read, query_tool)]),
        )
        for name, enabled, client_scope, read_token, write_token, expected in cases:
            with self.subTest(case=name):
                app = create_authority_app(store, AuthorityCredentials(read, write, scope[1]),
                                           literal_bsc=bsc if enabled else None)
                client = AuthorityClient(url, *client_scope, read_token, write_token)
                calls = []
                with TestClient(app, base_url=url, client=('127.0.0.1', 12345)) as transport:
                    def open_in_process(request, *, timeout, calls=calls):
                        headers = dict(request.header_items())
                        calls.append((headers['Authorization'], json.loads(request.data)['params']['name']))
                        response = transport.post(request.full_url, headers=headers, content=request.data)
                        response_headers = Message()
                        response_headers['Content-Type'] = response.headers['content-type']
                        return addinfourl(BytesIO(response.content), response_headers, url, response.status_code)

                    with patch.object(client._opener, 'open', side_effect=open_in_process):
                        put_options = dict(options, memory_id=memory_id, expires_at=expires_at,
                                           request_id='typed-association-fixture')
                        if name == 'enabled':
                            projection = client.bsc_put_association(*put, **put_options)
                            self.assertEqual(client.bsc_put_association(*put, **put_options), projection)
                            self.assertEqual({key: projection[key] for key in ('role', 'dimensions', 'memory_id', 'expires_at')},
                                             dict(options, memory_id=memory_id, expires_at=expires_at))
                            self.assertEqual(len(repo.backend.docs), 1)
                            self.assertEqual(client.bsc_query_association(*query, **options),
                                             {'result': [['red', 1.0]]})
                        else:
                            with self.assertRaises(AuthorityClientError):
                                client.bsc_put_association(*put, **put_options)
                            if name == 'read only':
                                self.assertEqual(client.bsc_query_association(*query, **options), {'result': []})
                            else:
                                with self.assertRaises(AuthorityClientError):
                                    client.bsc_query_association(*query, **options)
                            self.assertEqual(repo.backend.docs, {})
                self.assertEqual(calls, [('Bearer ' + token, tool) for token, tool in expected])

    def test_literal_bsc_dimension_schema_reports_native_bounds(self):
        from contracts.operations import argument_schema
        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_literal_bsc import SearchFixture

        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'vm', 'default')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, store)
        app = create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, 'default'),
                                   literal_bsc=bsc)
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + 'r' * 32}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/list', 'params': {}})
        tools = {tool['name']: tool['inputSchema'] for tool in response.json()['result']['tools']}
        for kind in ('sequence', 'association'):
            for action in ('put', 'query'):
                operation = f'bsc_{action}_{kind}'
                with self.subTest(operation=operation):
                    schema = tools[f'memory_{operation}']['properties']['dimensions']
                    expected = argument_schema(operation, 'dimensions') | {'minimum': 256}
                    self.assertEqual({key: schema.get(key) for key in ('type', 'minimum', 'maximum')},
                                     {key: expected[key] for key in ('type', 'minimum', 'maximum')})
                    self.assertEqual(schema['default'], 8192)

    def test_literal_bsc_dimension_validation_precedes_dispatch_for_all_tools(self):
        from contextlib import ExitStack

        from palimpsest.opensearch_aggregate import OpenSearchAggregate
        from palimpsest.opensearch_literal_bsc import OpenSearchLiteralBSC
        from tests.test_opensearch_literal_bsc import SearchFixture

        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        repo = OpenSearchAggregate(SearchFixture(), 'vm', 'default')
        repo.initialize()
        bsc = OpenSearchLiteralBSC(repo, store)
        app = create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, 'default'), literal_bsc=bsc)
        operations = {
            'bsc_put_association': {'subject': 'copper', 'relation': 'color', 'value': 'red'},
            'bsc_query_association': {'subject': 'copper', 'relation': 'color', 'candidates': ['red']},
            'bsc_put_sequence': {'items': ['copper', 'red']},
            'bsc_query_sequence': {'sequence': ['copper', 'red']},
        }
        with ExitStack() as stack:
            methods = {name: stack.enter_context(patch.object(bsc, name, return_value=(
                [] if name.startswith('bsc_query_') else {'id': 'fixture'}))) for name in operations}
            client = stack.enter_context(TestClient(app, base_url='http://127.0.0.1:15301',
                                                   client=('127.0.0.1', 12345)))
            for name, arguments in operations.items():
                token = ('r' if name.startswith('bsc_query_') else 'w') * 32
                for dimensions in (True, '256', 255, 256, 65536, 65537, None):
                    with self.subTest(name=name, dimensions=dimensions):
                        call = methods[name]
                        call.reset_mock()
                        options = {} if dimensions is None else {'dimensions': dimensions}
                        response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                               'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1,
                                               'method': 'tools/call', 'params': {'name': f'memory_{name}',
                                               'arguments': arguments | options}})
                        self.assertEqual(response.status_code, 200)
                        result = response.json()['result']
                        if dimensions is None or (type(dimensions) is int and 256 <= dimensions <= 65536):
                            self.assertFalse(result.get('isError', False), result)
                            self.assertEqual(call.call_count, 1)
                            position = {'bsc_put_association': 5, 'bsc_query_association': 4,
                                        'bsc_put_sequence': 2, 'bsc_query_sequence': 1}[name]
                            self.assertEqual(call.call_args.args[position], 8192 if dimensions is None else dimensions)
                        else:
                            self.assertTrue(result['isError'])
                            call.assert_not_called()

    def test_middleware_and_tool_authorization_offload_to_worker(self):
        import anyio

        class TrackedCredentials(AuthorityCredentials):
            def authenticate(self, token, workspace=None):
                threads.append(threading.get_ident())
                # A worker launched via AnyIO has access to the running portal;
                # an event-loop thread would reject from_thread.run_sync().
                anyio.from_thread.run_sync(lambda: None)
                return super().authenticate(token, workspace)

        threads = []
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        app = create_authority_app(store, TrackedCredentials('r' * 32, 'w' * 32, 'default'))
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + 'r' * 32}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': 'memory_health', 'arguments': {}}})
        result = response.json()['result']
        self.assertFalse(result.get('isError'), result)
        value = result.get('structuredContent') or json.loads(result['content'][0]['text'])
        self.assertTrue(value['authoritative'])
        self.assertEqual(len(threads), 2)

    def test_browse_sources_through_registered_http_tool(self):
        reader = 'r' * 32
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        store.remember('managed', 'hermes-builtin:user')
        store.remember('unrelated', 'other')
        app = create_authority_app(store, AuthorityCredentials(reader, 'w' * 32, 'default'))
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(name, **arguments):
                return client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                   'Authorization': 'Bearer ' + reader}, json={'jsonrpc': '2.0', 'id': 1,
                                   'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}
                                   ).json()['result']

            def data(result):
                self.assertFalse(result.get('isError'), result)
                return result.get('structuredContent') or json.loads(result['content'][0]['text'])

            self.assertIs(data(call('memory_health')).get('browse_sources'), True)
            page = data(call('memory_browse', sources=['hermes-builtin:user']))
            self.assertEqual((page['scope_count'], page['matched_count']), (2, 1))
            self.assertEqual([row['content'] for row in page['results']], ['managed'])
            for invalid in ([], [' '], ['a', 'b', 'c'], '["other"]', 'null'):
                self.assertTrue(call('memory_browse', sources=invalid)['isError'])

    def test_temporal_recall_through_registered_http_tool(self):
        reader, writer = 'r' * 32, 'w' * 32
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        app = create_authority_app(store, AuthorityCredentials(reader, writer, 'default'))
        with patch('sqlite3.connect', side_effect=AssertionError('no SQLite')), TestClient(
                app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as client:
            def call(name, arguments, token=reader):
                response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                       'Authorization': 'Bearer ' + token}, json={'jsonrpc': '2.0', 'id': 1,
                                       'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}})
                result = response.json()['result']
                self.assertFalse(result.get('isError'), result)
                return result.get('structuredContent') or json.loads(result['content'][0]['text'])

            record = call('memory_remember', {'content': 'Copper Orchid paused', 'source': 'test',
                          't_valid': '2026-01-01T00:00:00Z'}, writer)
            call('memory_correct', {'id': record['id'], 'content': 'Steel Otter cleared', 'source': 'test',
                 'expected_revision': 1, 't_valid': '2026-02-01T00:00:00Z'}, writer)
            point = '2026-01-15T00:00:00Z'
            result = call('memory_search_hybrid', {'query': 'Copper Orchid', 'as_of': point})
            self.assertEqual(result['as_of'], point)
            self.assertEqual([row['revision'] for row in result['results']], [1])

    def test_app_itself_denies_non_loopback_with_valid_token(self):
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        app = create_authority_app(store, AuthorityCredentials('r' * 32, 'w' * 32, 'default'))
        with TestClient(app, base_url='http://127.0.0.1:15301', client=('192.0.2.5', 12345)) as c:
            response = c.post('/mcp', headers={'Authorization': 'Bearer ' + 'r' * 32}, json={})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error'], 'loopback transport required')

    def test_authenticated_crud_is_sqlite_free_and_fail_closed(self):
        read = 'fixture-read-' + 'r' * 32
        write = 'fixture-write-' + 'w' * 32
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        store.initialize()
        app = create_authority_app(store, AuthorityCredentials(read, write, 'default'))
        with patch('sqlite3.connect', side_effect=AssertionError('SQLite must not open')), TestClient(
                app, base_url='http://127.0.0.1:15301', client=('127.0.0.1', 12345)) as c:
            def request(method, params, token=read, **extra):
                return c.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                               'Authorization': 'Bearer ' + token, **extra},
                              json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

            def call(name, arguments=None, token=read):
                response = request('tools/call', {'name': name, 'arguments': arguments or {}}, token)
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                result = data.get('result', data.get('error'))
                if not result.get('isError') and 'structuredContent' not in result:
                    result['structuredContent'] = json.loads(result['content'][0]['text'])
                return result

            self.assertEqual(request('tools/list', {}, 'unknown').status_code, 401)
            self.assertEqual(request('tools/list', {}, **{'x-palimpsest-workspace': 'other'}).status_code, 403)
            tools = request('tools/list', {}).json()['result']['tools']
            self.assertEqual({t['name'] for t in tools}, {'memory_health', 'memory_usage', 'memory_search_hybrid', 'memory_inspect', 'memory_browse',
                             'memory_temporal_normalize',
                             'memory_remember', 'memory_correct', 'memory_forget', 'memory_forget_receipt', 'memory_bsc_project_source',
                             'memory_bsc_association_recall', 'memory_bsc_sequence_recall',
                             'memory_set_retention', 'memory_retention_preview', 'memory_retention_execute',
                             'memory_retention_receipt', 'memory_correction_history', 'memory_conflict_explain',
                             'memory_conflict_history', 'memory_conflict_review'})
            # Reviewed conflict state needs the opted-in v4 layout; a v1 index
            # must not advertise a write it cannot persist.
            self.assertNotIn('memory_conflict_resolve', {t['name'] for t in tools})
            sequence_tool = next(t for t in tools if t['name'] == 'memory_bsc_sequence_recall')
            cursor = sequence_tool['inputSchema']['properties']['from_position']
            # Match the shipped SQLite MCP sequence cursor contract.
            self.assertEqual({key: cursor.get(key) for key in ('type', 'minimum', 'maximum', 'default')},
                             {'type': 'integer', 'minimum': 0, 'maximum': 255, 'default': 0})
            with patch.object(store, 'search', side_effect=AssertionError('invalid cursor reached search')) as search:
                for invalid in (-1, 256, True, '0', 0.0):
                    with self.subTest(invalid=invalid):
                        self.assertTrue(call('memory_bsc_sequence_recall', {
                            'episode': 'Copper Orchid', 'from_position': invalid,
                        })['isError'])
                search.assert_not_called()
            self.assertTrue(call('memory_health')['structuredContent']['authoritative'])
            receipt = call('memory_retention_receipt', {'request_id': 'unseen-request'})['structuredContent']
            self.assertEqual(receipt['status'], 'not_found')
            self.assertEqual(call('memory_health')['structuredContent']['credential_role'], 'read')
            self.assertEqual(call('memory_health', token=write)['structuredContent']['credential_role'], 'write')
            payload = {'content': 'Copper Orchid is the fixture project.', 'source': 'test', 'request_id': 'http-fixture'}
            self.assertTrue(call('memory_remember', payload)['isError'])
            self.assertTrue(call('memory_remember', dict(payload, workspace='forged'), write)['isError'])
            with self.assertLogs('palimpsest.authority.audit', level='INFO') as audit:
                created = call('memory_remember', payload, write)['structuredContent']
            ident = created['id']
            self.assertTrue(call('memory_set_retention', {'id': ident, 'expires_at': '2026-01-01T00:00:00Z',
                                'expected_revision': 1})['isError'])
            preview = call('memory_retention_preview', {'now': '2026-01-01T00:00:00Z'})['structuredContent']
            self.assertEqual(preview['counts']['eligible'], 0)

            self.assertTrue(call('memory_bsc_project_source', {'id': ident})['isError'])
            self.assertTrue(call('memory_bsc_project_source', {'id': ident}, write)['isError'])
            with patch('palimpsest.opensearch_hms.OpenSearchBSC._verify', return_value=False):
                association = call('memory_bsc_association_recall', {'subject': 'Copper Orchid', 'relation': 'owner'})
            self.assertEqual(association['structuredContent']['results'], [])
            events = [json.loads(event.getMessage()) for event in audit.records]
            self.assertEqual([e['phase'] for e in events], ['started', 'confirmed'])
            self.assertEqual(events[0]['event_id'], events[1]['event_id'])
            self.assertEqual(events[1]['credential'], 'authority-writer')
            self.assertEqual(events[1]['operation'], 'remember')
            self.assertEqual(events[1]['record_id'], ident)
            self.assertNotIn(payload['content'], str(events))
            self.assertNotIn(write, str(events))
            self.assertEqual(call('memory_browse')['structuredContent']['results'][0]['id'], ident)
            search = call('memory_search_hybrid', {'query': 'Copper Orchid'})['structuredContent']
            self.assertEqual(search['results'][0]['id'], ident)
            long_query = 'project ' * 180 + 'Copper Orchid' + ' project' * 130
            long_search = call('memory_search_hybrid', {'query': long_query, 'prefetch': True})['structuredContent']
            self.assertEqual([row['id'] for row in long_search['results']], [ident])
            corrected = call('memory_correct', {'id': ident, 'expected_revision': 1,
                             'content': 'Silver Orchid is the fixture project.', 'source': 'test'}, write)['structuredContent']
            self.assertEqual(corrected['revision'], 2)
            self.assertTrue(call('memory_forget', {'id': ident, 'expected_revision': 1}, write)['isError'])
            self.assertEqual(call('memory_forget', {'id': ident, 'expected_revision': 2}, write)['structuredContent']['status'], 'deleted')
            self.assertTrue(call('memory_inspect', {'id': ident})['isError'])
            self.assertEqual(call('memory_search_hybrid', {'query':'Copper Orchid','prefetch':True})['structuredContent']['results'], [])
            usage = call('memory_usage')['structuredContent']['windows']['since_start']
            self.assertEqual(usage['remember']['calls'], 1)  # unauthorized attempt excluded
            self.assertEqual(usage['prefetch']['empty'], 1)
            self.assertEqual(usage['prefetch']['ok'], 1)
            self.assertEqual(usage['search']['ok'], 1)
            self.assertEqual(usage['forget']['errors'], 1)
            self.assertEqual(usage['forget']['ok'], 1)
