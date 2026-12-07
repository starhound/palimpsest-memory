"""In-process native JSON contract; no listener or cluster."""
import asyncio
import hashlib
import threading
import unittest
from unittest.mock import Mock, call, patch

import httpx

from adapters.opensearch_json import create_app
from palimpsest.authority_client import AuthorityClientError
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_service import AuthorityPrincipal, OpenSearchService
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class NativeJsonTests(unittest.IsolatedAsyncioTestCase):
    async def test_typed_exact_revision_uses_native_json_and_never_falls_back(self):
        from adapters.opensearch_json_client import OpenSearchJsonClient

        _, fixture_service, registry, credential = self.boundary_fixture()
        authority = fixture_service._authority
        service = OpenSearchService(authority, enable_exact_revision_metadata=True)
        writer = AuthorityPrincipal(*service.scope, 'write', 'writer')
        ident = service.dispatch('remember', {'content': 'original body', 'source': 'original'}, writer)['id']
        service.dispatch('correct', {'id': ident, 'content': 'new body', 'source': 'changed',
                                     'expected_revision': 1}, writer)
        async with OpenSearchJsonClient(service, registry, 'synthetic-token') as client:
            old = await client.select_retained_revision(ident, revision=1)
            tip = await client.select_retained_revision(ident, revision=2)
            self.assertEqual(old.keys(), {'id', 'revision', 'updated_at', 'source', 'category',
                                          'status', 't_valid', 't_invalid', 'content_sha256'})
            self.assertEqual((old['id'], old['revision'], old['source'], old['status']),
                             (ident, 1, 'original', 'superseded'))
            self.assertEqual((tip['revision'], tip['source'], tip['status']), (2, 'changed', 'active'))
            self.assertEqual(old['content_sha256'], hashlib.sha256(b'original body').hexdigest())
            assert isinstance(registry._enumerate, Mock)
            self.assertEqual(registry._enumerate.call_args_list, [call(authentication=True)] * 2)
            with patch.object(authority.backend, '_request', side_effect=RuntimeError('fixture detail')):
                with self.assertRaisesRegex(AuthorityClientError, 'refused or unconfirmed'):
                    await client.select_retained_revision(ident, revision=1)
            for revision in (True, 3):
                with self.assertRaises(AuthorityClientError):
                    await client.select_retained_revision(ident, revision=revision)
            credential['revoked_at'] = '2025-01-01T00:00:00Z'
            with self.assertRaises(AuthorityClientError):
                await client.select_retained_revision(ident, revision=1)
            credential['revoked_at'] = None
            registry.namespace = 'other'
            with self.assertRaises(AuthorityClientError):
                await client.select_retained_revision(ident, revision=1)
            registry.namespace = service.scope[0]

        async with OpenSearchJsonClient(OpenSearchService(authority), registry, 'synthetic-token') as client:
            with self.assertRaises(AuthorityClientError):
                await client.select_retained_revision(ident, revision=1)

    async def test_typed_exact_revision_rejects_malformed_http_responses(self):
        from starlette.responses import JSONResponse, Response

        from adapters.opensearch_json_client import OpenSearchJsonClient

        _, fixture_service, registry, _ = self.boundary_fixture()
        service = OpenSearchService(fixture_service._authority, enable_exact_revision_metadata=True)
        ident = service.dispatch('remember', {'content': 'fixture', 'source': 'fixture'},
                                 AuthorityPrincipal(*service.scope, 'write'))['id']
        result = service.dispatch('select_retained_revision', {'id': ident, 'revision': 1},
                                  AuthorityPrincipal(*service.scope, 'read'))
        cases = {
            'mixed envelope': {'result': result, 'error': {}},
            'extra envelope key': {'result': result, 'extra': None},
            'missing field': {'result': {k: v for k, v in result.items() if k != 'source'}},
            'extra field': {'result': {**result, 'content': 'fixture'}},
            'non-object envelope': [result],
            'non-object result': {'result': [result]},
        }
        for field, value in [('id', None), ('id', 'other'), ('revision', True), ('revision', 1.0),
                             ('revision', 2), ('updated_at', None), ('source', 42), ('category', []),
                             ('status', []), ('status', 'deleted'), ('t_valid', False),
                             ('t_invalid', {}), ('content_sha256', None), ('content_sha256', 'a' * 63),
                             ('content_sha256', 'A' * 64), ('content_sha256', 'g' * 64)]:
            cases[f'{field}={value!r}'] = {'result': {**result, field: value}}
        responses: dict[str, Response] = {label: JSONResponse(body) for label, body in cases.items()}
        responses['wrong status'] = JSONResponse({'result': result}, status_code=201)
        responses['wrong media type'] = Response(JSONResponse({'result': result}).body, media_type='text/plain')
        responses['duplicate result'] = Response(b'{"result":null,' + JSONResponse({'result': result}).body[1:],
                                                 media_type='application/json')
        responses['invalid JSON'] = Response(b'{', media_type='application/json')

        pending = iter(responses.values())

        async def app(scope, receive, send):
            await next(pending)(scope, receive, send)

        with patch('adapters.opensearch_json_client.create_app', return_value=app):
            async with OpenSearchJsonClient(service, registry, 'synthetic-token') as client:
                for label in responses:
                    with self.subTest(label=label), self.assertRaisesRegex(AuthorityClientError, 'refused or unconfirmed'):
                        await client.select_retained_revision(ident, revision=1)

    async def test_scoped_metadata_only_dispatch(self):
        scope = ('synthetic', 'workspace')
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        authority.initialize()
        service = OpenSearchService(authority, enable_exact_revision_metadata=True)
        ident = service.dispatch('remember', {'content': 'synthetic body', 'source': 'fixture'},
                                 AuthorityPrincipal(*scope, 'write'))['id']
        registry = OpenSearchCredentialRegistry(Mock(index='fixture-credentials'), *scope)
        reader = Principal('reader', 'agent', 'fixture', scope[1], 'agent', 'fixture-id')
        registry.authenticate = Mock(return_value=reader)
        app = create_app(service, registry, max_body_bytes=512)
        payload = {'operation': 'select_retained_revision', 'args': {'id': ident, 'revision': 1}}
        headers = {'Authorization': 'Bearer fixture-token'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
            async def post(**changes):
                return await client.post('/v1/dispatch', json={**payload, **changes}, headers=headers)

            response = await post()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {'result': service.dispatch(
                payload['operation'], payload['args'], AuthorityPrincipal(*scope, 'read'))})
            self.assertNotIn('synthetic body', response.text)
            registry.authenticate.assert_called_once_with('fixture-token', workspace=scope[1])
            with patch.object(service, 'dispatch', wraps=service.dispatch) as dispatch:
                for changes, status, code in [
                    ({'operation': 'usage'}, 400, 'unknown_operation'),
                    ({'operation': 'remember'}, 400, 'unknown_operation'),
                    ({'args': {'id': ident, 'revision': True}}, 400, 'invalid_args'),
                    ({'workspace': 'other'}, 400, 'invalid_request'),
                    ({'args': {'id': 'x' * 512, 'revision': 1}}, 413, 'body_too_large'),
                ]:
                    with self.subTest(changes=changes):
                        response = await post(**changes)
                        self.assertEqual((response.status_code, response.json()['error']['code']), (status, code))
                registry.authenticate.return_value = Principal('reader', 'agent', 'fixture', 'other', 'agent', 'id')
                self.assertEqual((await post()).status_code, 403)
                registry.authenticate.side_effect = AuthenticationError('revoked')
                self.assertEqual((await post()).status_code, 401)
                self.assertEqual(dispatch.call_count, 0)

            registry.authenticate.side_effect = None
            registry.authenticate.return_value = reader
            duplicate = await client.post('/v1/dispatch', headers=headers, content=(
                '{"operation":"select_retained_revision","args":{"id":"fixture","revision":1,"revision":2}}'
            ))
            self.assertEqual(duplicate.json()['error']['code'], 'invalid_request')
            self.assertEqual((await client.post('/v1/dispatch', json=payload)).status_code, 401)

        disabled = create_app(OpenSearchService(authority), registry)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(disabled), base_url='http://fixture') as client:
            response = await client.post('/v1/dispatch', json=payload, headers=headers)
            self.assertEqual((response.status_code, response.json()['error']['code']), (400, 'unknown_operation'))

        registry.namespace = 'other'
        with self.assertRaisesRegex(ValueError, 'scopes must match'):
            create_app(service, registry)

    async def test_health_is_scoped_read_only_and_fails_closed(self):
        scope = ('synthetic', 'workspace')
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        authority.initialize()
        service = OpenSearchService(authority)  # independent of revision metadata opt-in
        registry = OpenSearchCredentialRegistry(Mock(index='fixture-credentials'), *scope)
        registry.authenticate = Mock()
        app = create_app(service, registry)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
            async def post(args, operation='health'):
                return await client.post('/v1/dispatch', json={'operation': operation, 'args': args},
                                         headers={'Authorization': 'Bearer fixture-token'})

            with patch.object(service, 'dispatch', wraps=service.dispatch) as dispatch, \
                    patch.object(authority.backend, '_request', wraps=authority.backend._request) as request:
                for role in ('agent', 'read-write', 'admin'):
                    registry.authenticate.return_value = Principal('reader', 'agent', 'fixture', scope[1], role, 'id')
                    response = await post({})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {'result': {
                        'status': 'ok', 'engine': 'Palimpsest', 'memory_backend': 'opensearch',
                        'authoritative': True, 'schema': authority._mapping()['_meta']['schema'],
                        'namespace': scope[0], 'workspace': scope[1],
                        'embedding_dimension': authority.backend.dimension, 'credential_role': 'read',
                    }})
                self.assertEqual(dispatch.call_args_list, [
                    call('health', {}, principal=AuthorityPrincipal(*scope, 'read', 'reader')),
                ] * 3)
                self.assertEqual(request.call_args_list, [call('GET', ''), call('GET', '/', root=True)] * 3)
                dispatch.reset_mock()
                request.reset_mock()
                for args, operation, code in [
                    ({'workspace': 'other'}, 'health', 'unsupported_argument'),
                    ([], 'health', 'invalid_args'),
                    ({}, 'memory_health', 'unknown_operation'),
                ]:
                    response = await post(args, operation)
                    self.assertEqual((response.status_code, response.json()['error']['code']), (400, code))
                reader = registry.authenticate.return_value
                registry.authenticate.return_value = Principal('reader', 'agent', 'fixture', 'other', 'agent', 'id')
                self.assertEqual((await post({})).status_code, 403)
                dispatch.assert_not_called()
                request.assert_not_called()
                registry.authenticate.return_value = reader
                request.side_effect = RuntimeError('synthetic backend failure')
                response = await post({})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['error']['code'], 'authority_unavailable')
                self.assertNotIn('synthetic backend failure', response.text)
                request.assert_called_once_with('GET', '')

    async def test_health_rejects_malformed_verification_envelopes(self):
        client, service, _, _ = self.boundary_fixture()
        authority = service._authority
        backend = authority.backend
        index = backend._request('GET', '')
        root = backend._request('GET', '/', root=True)
        service.dispatch = OpenSearchService(authority).dispatch

        async def post():
            return await client.post('/v1/dispatch', json={'operation': 'health', 'args': {}},
                                     headers={'Authorization': 'Bearer synthetic-token'})

        baseline = await post()
        self.assertEqual(baseline.status_code, 200)
        info = index[backend.index]
        index_settings = info['settings']['index']

        def with_index_settings(**changes):
            return {backend.index: {**info, 'settings': {
                **info['settings'], 'index': {**index_settings, **changes},
            }}}

        def with_required_routing(required):
            return {backend.index: {**info, 'mappings': {
                **info['mappings'], '_routing': {'required': required},
            }}}

        for bad_index, bad_root in (
            (index, None),
            (index, {**root, 'version': None}),
            (index, {**root, 'version': 'synthetic backend detail'}),
            ({backend.index: None}, root),
            ({backend.index: {**index[backend.index], 'settings': None}}, root),
            ({backend.index: {**info, 'mappings': []}}, root),
            (with_index_settings(knn=1), root),
            (with_index_settings(**{'knn.derived_source.enabled': 0}), root),
            (with_required_routing(0), root),
            (with_required_routing(None), root),
            (with_required_routing(''), root),
        ):
            with self.subTest(index_type=type(bad_index[backend.index]), root=bad_root), \
                    patch.object(backend, '_request', side_effect=[bad_index, bad_root]) as request:
                response = await post()
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()['error']['code'], 'authority_unavailable')
                self.assertNotIn('synthetic backend detail', response.text)
                self.assertEqual(request.call_args_list, [call('GET', '')] +
                                 ([call('GET', '/', root=True)] if bad_index is index else []))
        self.assertEqual((await post()).json(), baseline.json())

    def boundary_fixture(self, **limits):
        scope = ('synthetic', 'workspace')
        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *scope)
        authority.initialize()
        service = OpenSearchService(authority, enable_exact_revision_metadata=True)
        service.dispatch = Mock(return_value={'revision': 1})
        registry = OpenSearchCredentialRegistry(Mock(index='fixture-credentials'), *scope)
        token = 'synthetic-token'
        credential = {'id': 'fixture-id', 'token_hash': registry._token_hash(token), 'revoked_at': None}
        principal = {'principal_id': 'reader', 'agent': 'fixture', 'deployment': 'test',
                     'role': 'agent', 'revoked_at': None, 'credentials': [credential]}
        registry._enumerate = Mock(return_value=[{'_id': 'reader', '_source': principal}])
        app = create_app(service, registry, **limits)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture')
        self.addAsyncCleanup(client.aclose)
        return client, service, registry, credential

    async def test_native_authentication_is_fresh_scoped_and_fails_closed(self):
        client, service, registry, credential = self.boundary_fixture()
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        args = {'id': 'fixture', 'revision': 1}
        operation = 'memory_select_retained_revision'

        async def post():
            return await client.post('/v1/dispatch', json={'operation': operation, 'args': args},
                                     headers={'Authorization': 'Bearer synthetic-token'})

        self.assertEqual((await post()).status_code, 200)
        service.dispatch.assert_called_once_with(
            operation, args, principal=AuthorityPrincipal('synthetic', 'workspace', 'read', 'reader'))
        credential['revoked_at'] = '2025-01-01T00:00:00Z'
        self.assertEqual((await post()).status_code, 401)
        registry._enumerate.side_effect = RuntimeError('synthetic registry failure')
        response = await post()
        self.assertEqual((response.status_code, response.json()['error']['code']), (503, 'authority_unavailable'))
        self.assertNotIn('synthetic registry failure', response.text)

        def change_scope(**_):
            registry.workspace = 'other'
            return registry._enumerate.return_value

        credential['revoked_at'] = None
        registry._enumerate.side_effect = change_scope
        self.assertEqual((await post()).status_code, 403)  # scope changed during auth
        self.assertEqual((await post()).status_code, 403)  # rejected before auth
        self.assertEqual(registry._enumerate.call_args_list, [call(authentication=True)] * 4)
        self.assertEqual(service.dispatch.call_count, 1)

    async def test_header_and_streaming_body_boundaries(self):
        client, service, registry, _ = self.boundary_fixture(max_body_bytes=8, body_timeout=0.05)
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        for values in ([], ['Basic synthetic-token'], ['Bearer  synthetic-token'],
                       ['Bearer synthetic-token', 'Bearer synthetic-token'], ['Bearer ' + 'x' * 4090]):
            with self.subTest(header_count=len(values), lengths=list(map(len, values))):
                response = await client.post('/v1/dispatch', content=b'{}',
                                             headers=[('Authorization', value) for value in values])
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers['WWW-Authenticate'], 'Bearer')
        registry._enumerate.assert_not_called()
        response = await client.post('/v1/dispatch', content=b'{}',
                                     headers={'Authorization': 'bEaReR ' + 'x' * 4089})
        self.assertEqual(response.status_code, 401)
        registry._enumerate.assert_called_once_with(authentication=True)  # 4096 is accepted for auth
        registry._enumerate.reset_mock()

        async def oversized():
            yield b'1234'
            yield b'56789'

        async def stalled():
            yield b'{'
            await asyncio.Event().wait()

        for stream, status, code in [(oversized, 413, 'body_too_large'), (stalled, 408, 'body_timeout')]:
            response = await asyncio.wait_for(client.post('/v1/dispatch', content=stream()), 2)
            self.assertEqual((response.status_code, response.json()['error']['code']), (status, code))
        registry._enumerate.assert_not_called()
        service.dispatch.assert_not_called()

    async def test_trailing_slash_is_not_redirected(self):
        client, service, registry, _ = self.boundary_fixture()
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        for follow in (False, True):
            with self.subTest(follow_redirects=follow):
                response = await client.post(
                    '/v1/dispatch/', follow_redirects=follow,
                    headers={'Authorization': 'Bearer synthetic-token'},
                    json={'operation': 'select_retained_revision',
                          'args': {'id': 'fixture', 'revision': 1}},
                )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()['error']['code'], 'not_found')
                self.assertNotIn('location', response.headers)
                self.assertEqual(response.history, [])
        registry._enumerate.assert_not_called()
        service.dispatch.assert_not_called()

    async def test_host_cancellation_does_not_free_worker_capacity(self):
        client, service, registry, _ = self.boundary_fixture(max_requests=1)
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        entered = asyncio.Event()
        exited = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def blocking_dispatch(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            try:
                if not release.wait(5):
                    raise RuntimeError('test did not release worker')
                return {'revision': 1}
            finally:
                loop.call_soon_threadsafe(exited.set)

        service.dispatch.side_effect = blocking_dispatch

        async def post():
            return await client.post('/v1/dispatch', headers={'Authorization': 'Bearer synthetic-token'},
                                     json={'operation': 'select_retained_revision',
                                           'args': {'id': 'fixture', 'revision': 1}})

        first = asyncio.create_task(post())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(first, 2)
            response = await asyncio.wait_for(post(), 2)
            self.assertEqual((response.status_code, response.json()['error']['code']), (503, 'overloaded'))
            self.assertFalse(exited.is_set())
            registry._enumerate.assert_called_once_with(authentication=True)
            service.dispatch.assert_called_once()
        finally:
            release.set()
            await asyncio.wait_for(exited.wait(), 2)
        # The dispatch barrier precedes the worker's return. Wait for readmission,
        # not an assumed ordering between the thread's exit signal and slot release.
        async def readmit():
            while True:
                response = await post()
                if response.status_code != 503:
                    return response

        self.assertEqual((await asyncio.wait_for(readmit(), 2)).status_code, 200)
        self.assertEqual(service.dispatch.call_count, 2)

    async def test_saturation_holds_through_worker_completion(self):
        client, service, registry, _ = self.boundary_fixture(max_requests=1, body_timeout=0.05)
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def blocking_dispatch(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise RuntimeError('test did not release worker')
            return {'revision': 1}

        service.dispatch.side_effect = blocking_dispatch

        async def post():
            return await client.post('/v1/dispatch', headers={'Authorization': 'Bearer synthetic-token'},
                                     json={'operation': 'select_retained_revision',
                                           'args': {'id': 'fixture', 'revision': 1}})

        first = asyncio.create_task(post())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.sleep(0.1)  # longer than the body-only deadline
            self.assertFalse(first.done())
            response = await asyncio.wait_for(post(), 2)
            self.assertEqual((response.status_code, response.json()['error']['code']), (503, 'overloaded'))
            registry._enumerate.assert_called_once_with(authentication=True)
            self.assertEqual(service.dispatch.call_count, 1)
        finally:
            release.set()
            completed = await asyncio.wait_for(first, 2)
        self.assertEqual(completed.status_code, 200)
        self.assertEqual((await post()).status_code, 200)
