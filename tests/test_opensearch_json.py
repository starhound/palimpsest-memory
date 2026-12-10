"""Native JSON ASGI contract; only the opt-in case uses disposable OpenSearch."""
import asyncio
import hashlib
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx

from adapters.opensearch_json import create_app
from benchmarks.bench_authority_retrieval import (
    ENDPOINT,
    is_missing,
    owned_index_uuid,
    verify_cluster,
)
from palimpsest.authority_client import AuthorityClientError
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from palimpsest.opensearch_service import AuthorityPrincipal, OpenSearchService
from palimpsest.security import AuthenticationError, Principal
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


async def _exercise_browse_readback(case, authority, registry):
    backend = authority.backend
    original, withdrawn, stable = [
        authority.remember(f'Synthetic browse {label}.', 'fixture')
        for label in ('original', 'withdrawn', 'unchanged')
    ]
    original_id, withdrawn_id, stable_id = (row['id'] for row in (original, withdrawn, stable))
    replacement = 'Synthetic browse replacement.'
    request = backend._request
    searches, readbacks = [], []

    def interleave(method, path, body=None, **kwargs):
        reply = request(method, path, body, **kwargs)
        route = urlsplit(path)
        if method == 'POST' and route.path == '/_search':
            searches.append(reply['hits']['hits'])
            # Hold the actual search response across confirmed mutations. No mocked
            # hits, refresh scheduling assumptions, or races with another thread.
            if len(searches) == 1:
                authority.correct(original_id, replacement, 'fixture', expected_revision=1)
                authority.forget(withdrawn_id, expected_revision=1)
        elif method == 'POST' and route.path == '/_mget':
            assert body is not None
            readbacks.append((route.query, body['ids'], reply['docs']))
        return reply

    app = create_app(OpenSearchService(authority), registry, enable_browse=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
        async def browse():
            response = await client.post('/v1/dispatch', headers={'Authorization': 'Bearer synthetic-token'},
                                         json={'operation': 'browse', 'args': {'limit': 3}})
            case.assertEqual(response.status_code, 200, response.text)
            case.assertEqual(set(response.json()), {'result'})
            return response.json()['result']

        case.assertCountEqual((await browse())['results'], [original, withdrawn, stable])
        with patch.object(backend, '_request', side_effect=interleave):
            page = await browse()
        case.assertEqual(page, {'results': [stable], 'next_offset': None})
        case.assertEqual(len(searches), 1)
        hits = searches[0]
        case.assertCountEqual([hit['_id'] for hit in hits], [original_id, withdrawn_id, stable_id])
        case.assertEqual(len(readbacks), 1)
        query, requested_ids, docs = readbacks[0]
        case.assertEqual(parse_qs(query).get('realtime'), ['true'])
        case.assertEqual(requested_ids, [hit['_id'] for hit in hits])
        case.assertEqual([doc['_id'] for doc in docs], requested_ids)

        current = {doc['_id']: doc for doc in docs}
        for hit in hits:
            doc = current[hit['_id']]
            case.assertIs(doc['found'], True)
            if hit['_id'] == stable_id:
                case.assertEqual((doc['_seq_no'], doc['_primary_term']), (hit['_seq_no'], hit['_primary_term']))
            else:
                case.assertGreater(doc['_seq_no'], hit['_seq_no'])
        corrected, tombstone = (current[ident]['_source'] for ident in (original_id, withdrawn_id))
        case.assertEqual((corrected['state'], corrected['revision'], corrected['content']), ('active', 2, replacement))
        case.assertEqual((tombstone['state'], tombstone['revision']), ('forgotten', 2))
        case.assertNotIn('content', tombstone)

        # A fresh search must admit the correction; rejecting either ID forever
        # (or returning an empty page after any stale hit) is not sufficient.
        fresh = await browse()
        case.assertIsNone(fresh['next_offset'])
        case.assertCountEqual([(row['id'], row['revision'], row['content']) for row in fresh['results']], [
            (original_id, 2, replacement), (stable_id, 1, stable['content']),
        ])


@unittest.skipUnless(os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT'), 'requires disposable loopback OpenSearch')
class LiveNativeJsonTests(unittest.IsolatedAsyncioTestCase):
    async def test_browse_realtime_readback_after_correction_and_forget(self):
        self.assertEqual(os.environ['PALIMPSEST_TEST_OPENSEARCH_PORT'], '19273')
        prefix = 'palimpsest-json-browse-' + uuid4().hex

        def backend(suffix):
            return NativeOpenSearchVectorStore(ENDPOINT, prefix + suffix, 2, auth_mode='none', timeout=10)

        authority = OpenSearchAuthority(backend('-records'), Embeddings(), 'synthetic', prefix)
        registry = OpenSearchCredentialRegistry(backend('-credentials'), authority.namespace, authority.workspace)
        with patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')):
            self.initialize_disposable_index(authority)
            self.initialize_disposable_index(registry)
            registry.provision('json-reader', 'fixture', registry.workspace, 'agent', token='synthetic-token')
            await _exercise_browse_readback(self, authority, registry)

    def initialize_disposable_index(self, owner):
        backend = owner.backend

        def cluster_identity():
            root = verify_cluster(backend)
            self.assertEqual(root['name'], 'disposable-contract-node')
            return root['cluster_uuid']

        cluster_uuid = cluster_identity()
        mapping = owner._mapping()
        index_uuid = None

        def read_index():
            return backend._request('GET', '', allow_not_found=True)

        def cleanup():
            self.assertEqual(cluster_identity(), cluster_uuid)
            current = read_index()
            if is_missing(current, backend.index):
                return
            # If creation was interrupted, still require our unique scope/schema
            # on the exact concrete index proven absent before the PUT.
            observed = owned_index_uuid(current, backend.index, mapping['_meta'])
            if index_uuid is not None:
                self.assertEqual(observed, index_uuid)
            self.assertIs(backend._request('DELETE', '')['acknowledged'], True)
            self.assertTrue(is_missing(read_index(), backend.index))

        self.assertTrue(is_missing(read_index(), backend.index))
        self.addCleanup(cleanup)
        created = backend._request('PUT', '', {'settings': {'index': {
            'number_of_replicas': 0, 'knn': True, 'knn.derived_source.enabled': False, 'refresh_interval': '1s',
        }}, 'mappings': mapping})
        self.assertIs(created['acknowledged'], True)
        self.assertEqual(created['index'], backend.index)
        index_uuid = owned_index_uuid(read_index(), backend.index, mapping['_meta'])
        owner.verify()


class NativeJsonTests(unittest.IsolatedAsyncioTestCase):
    async def test_browse_realtime_readback_after_correction_and_forget_in_process(self):
        _, service, registry, _ = self.boundary_fixture()
        with patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')):
            await _exercise_browse_readback(self, service._authority, registry)

    async def test_browse_gate_scope_and_arguments(self):
        disabled, service, registry, credential = self.boundary_fixture()
        assert isinstance(service.dispatch, Mock)
        bearer = {'Authorization': 'Bearer synthetic-token'}

        async def post(client, operation='browse', args=None, *, headers=bearer):
            return await client.post('/v1/dispatch', json={
                'operation': operation, 'args': {} if args is None else args,
            }, headers=headers)

        for operation in ('browse', 'memory_browse'):
            response = await post(disabled, operation)
            self.assertEqual((response.status_code, response.json()['error']['code']), (400, 'unknown_operation'))
        service.dispatch.assert_not_called()
        for value in (1, 'true', None):
            with self.assertRaises(ValueError):
                create_app(service, registry, enable_browse=value)
        service.dispatch.return_value = {'results': [], 'next_offset': None}
        app = create_app(service, registry, enable_browse=True, max_body_bytes=192, body_timeout=0.05)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
            for operation, args, code in (
                ('inspect', {}, 'unknown_operation'), ('remember', {}, 'unknown_operation'),
                ('memory_memory_browse', {}, 'unknown_operation'),
                ('browse', {'namespace': 'other'}, 'unsupported_argument'),
                ('browse', {'workspace': 'other'}, 'unsupported_argument'),
                ('browse', {'role': 'write'}, 'unsupported_argument'),
                ('browse', [], 'invalid_args'),
                *[('browse', {key: value}, 'invalid_args') for key, value in (
                    ('limit', True), ('limit', 1.0), ('limit', 0), ('limit', 26),
                    ('offset', False), ('offset', -1), ('offset', 1001), ('offset', '1'),
                )],
            ):
                with self.subTest(operation=operation, args=args):
                    response = await post(client, operation, args)
                    self.assertEqual((response.status_code, response.json()['error']['code']), (400, code))
            self.assertEqual((await post(client, headers={})).status_code, 401)
            credential['revoked_at'] = '2025-01-01T00:00:00Z'
            self.assertEqual((await post(client)).status_code, 401)
            credential['revoked_at'] = None
            registry.workspace = 'other'
            self.assertEqual((await post(client)).status_code, 403)
            registry.workspace = service.scope[1]

            async def stalled():
                yield b'{"operation":"browse",'
                await asyncio.Event().wait()

            response = await asyncio.wait_for(client.post('/v1/dispatch', content=stalled(), headers=bearer), 2)
            self.assertEqual((response.status_code, response.json()['error']['code']), (408, 'body_timeout'))
            response = await post(client, args={'limit': 'x' * 192})
            self.assertEqual((response.status_code, response.json()['error']['code']), (413, 'body_too_large'))
            service.dispatch.assert_not_called()

            with patch.object(registry, 'authenticate') as authenticate:
                for role in ('agent', 'read-write', 'admin'):
                    authenticate.return_value = Principal('reader', 'agent', 'fixture', service.scope[1], role, 'id')
                    args = {'limit': 25, 'offset': 1000}
                    self.assertEqual((await post(client, 'memory_browse', args)).json(), {
                        'result': {'results': [], 'next_offset': None},
                    })
                self.assertEqual(service.dispatch.call_args_list, [
                    call('memory_browse', args, principal=AuthorityPrincipal(*service.scope, 'read', 'reader')),
                ] * 3)

    async def test_typed_browse_matches_sqlite_current_inventory_subset(self):
        from adapters.opensearch_json_client import OpenSearchJsonClient
        from palimpsest.store import Store

        _, fixture_service, registry, credential = self.boundary_fixture()
        authority = fixture_service._authority
        service = OpenSearchService(authority)  # independent of exact-revision opt-in
        backend = authority.backend
        writer = AuthorityPrincipal(*service.scope, 'write', 'writer')
        fields = ('content', 'category', 'status', 'workspace')
        with (TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as tmp,
              patch.dict(os.environ, {'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
                                      'PALIMPSEST_EMBEDDING_ENABLED': '0', 'LANGFUSE_ENABLED': '0'})):
            sqlite = Store(Path(tmp) / 'browse.sqlite3', namespace=service.scope[0], workspace=service.scope[1])
            ids = {}
            for day, label in enumerate(('Amber', 'Birch', 'Cedar', 'Dogwood'), 1):
                content = f'{label} is a synthetic inventory record.'
                timestamp = f'2026-01-{day:02d}T00:00:00Z'
                with (patch.object(sqlite, '_now', return_value=timestamp),
                      patch('palimpsest.opensearch_authority._now', return_value=timestamp)):
                    local = sqlite.remember(content, 'fixture')
                    remote = service.dispatch('remember', {'content': content, 'source': 'fixture'}, writer)
                    ids[remote['id']] = local['id']
                    if label == 'Dogwood':
                        sqlite.forget(local['id'])
                        service.dispatch('forget', {'id': remote['id'], 'expected_revision': 1}, writer)
            foreign = Store(Path(tmp) / 'browse.sqlite3', namespace=service.scope[0], workspace='foreign')
            foreign.remember('Synthetic foreign inventory record.', 'fixture')
            ordered = sorted(sqlite.list_facts(), key=lambda row: row['created_at'], reverse=True)
            self.assertEqual([row['content'].split()[0] for row in ordered], ['Cedar', 'Birch', 'Amber'])
            expected = [{key: row[key] for key in ('id', *fields)} for row in ordered]

        exemplar = backend.documents[next(iter(ids))]
        for foreign_id, changes in (('e' * 32, {'namespace': 'foreign'}), ('f' * 32, {'workspace': 'foreign'})):
            backend.documents[foreign_id] = {**exemplar, '_id': foreign_id, '_source': {
                **exemplar['_source'], **changes, 'updated_at': '2026-02-01T00:00:00Z',
            }}
        with (patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')),
              patch.object(backend, '_request', wraps=backend._request) as request):
            async with OpenSearchJsonClient(service, registry, 'synthetic-token') as disabled:
                with self.assertRaises(AuthorityClientError):
                    await disabled.browse()
            request.assert_not_called()
            async with OpenSearchJsonClient(service, registry, 'synthetic-token', enable_browse=True) as client:
                for offset, next_offset in ((0, 2), (2, None), (4, None)):
                    with self.subTest(offset=offset):
                        request.reset_mock()
                        page = await client.browse(limit=2, offset=offset)
                        self.assertEqual(page['next_offset'], next_offset)
                        rows = [{'id': ids[row['id']], **{key: row[key] for key in fields}}
                                for row in page['results']]
                        self.assertEqual(rows, expected[offset:offset + 2])
                        self.assertEqual([row['namespace'] for row in page['results']], [service.scope[0]] * len(rows))
                        searches = [item.args[2] for item in request.call_args_list
                                    if item.args[1].startswith('/_search?')]
                        self.assertEqual([(body['from'], body['size']) for body in searches], [(offset, 3)])
                        readbacks = [item for item in request.call_args_list if item.args[1].startswith('/_mget?')]
                        self.assertEqual(len(readbacks), int(bool(rows)))
                        if rows:
                            self.assertIn('realtime=true', readbacks[0].args[1])
                            self.assertEqual(readbacks[0].args[2]['ids'], [row['id'] for row in page['results']])
                self.assertEqual(len((await client.browse())['results']), 3)
                with self.assertRaises(AuthorityClientError):
                    await client.select_retained_revision(next(iter(ids)), revision=1)
                credential['revoked_at'] = '2025-01-01T00:00:00Z'
                request.reset_mock()
                with self.assertRaises(AuthorityClientError):
                    await client.browse()
                request.assert_not_called()

    async def test_browse_backend_failure_is_sanitized_without_fallback(self):
        _, fixture_service, registry, _ = self.boundary_fixture()
        service = OpenSearchService(fixture_service._authority)
        backend = service._authority.backend
        original = backend._request

        def failed_search(method, path, *args, **kwargs):
            if path.startswith('/_search?'):
                raise RuntimeError('synthetic private backend detail')
            return original(method, path, *args, **kwargs)

        app = create_app(service, registry, enable_browse=True)
        with (patch('sqlite3.connect', side_effect=AssertionError('unexpected SQLite access')),
              patch.object(backend, '_request', side_effect=failed_search) as request):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://fixture') as client:
                response = await client.post('/v1/dispatch', json={'operation': 'browse', 'args': {}},
                                             headers={'Authorization': 'Bearer synthetic-token'})
            self.assertEqual((response.status_code, response.json()), (503, {'error': {
                'code': 'authority_unavailable', 'message': 'OpenSearch authority unavailable',
            }}))
            self.assertEqual([item.args[:2] for item in request.call_args_list], [
                ('GET', ''), ('GET', '/'), ('POST', '/_search?allow_partial_search_results=false'),
            ])

    async def test_typed_browse_rejects_unconfirmed_pages(self):
        from starlette.responses import JSONResponse

        from adapters.opensearch_json_client import OpenSearchJsonClient

        _, service, registry, _ = self.boundary_fixture()
        row = service._authority.remember('Synthetic inventory row.', 'fixture')
        page = {'results': [row], 'next_offset': 2}  # underfilled when realtime readback drops a hit
        malformed = [
            {**page, 'next_offset': value} for value in (True, '2', 1, 3, 1001)
        ] + [
            {**page, 'results': rows} for rows in (
                {}, [row, row], [row] * 3,
                *[[{**row, key: value}] for key, value in (
                    ('namespace', 'foreign'), ('workspace', 'foreign'), ('revision', True),
                    ('content', None), ('entities', [1]), ('status', 'superseded'), ('history', []),
                )],
                [{key: value for key, value in row.items() if key != 'source'}],
            )
        ] + [{**page, 'extra': None}]
        pending = iter([{'result': value} for value in malformed] + [
            {'result': page, 'error': {}}, {'result': page},
        ])

        async def app(scope, receive, send):
            await JSONResponse(next(pending))(scope, receive, send)

        with patch('adapters.opensearch_json_client.create_app', return_value=app):
            async with OpenSearchJsonClient(service, registry, 'synthetic-token', enable_browse=True) as client:
                for value in [*malformed, 'mixed envelope']:
                    with self.subTest(value=value), self.assertRaisesRegex(AuthorityClientError, 'refused or unconfirmed'):
                        await client.browse(limit=2)
                self.assertEqual(await client.browse(limit=2), page)

    async def test_typed_browse_enforces_native_row_bounds(self):
        from starlette.responses import JSONResponse

        from adapters.opensearch_json_client import OpenSearchJsonClient

        _, service, registry, _ = self.boundary_fixture()
        row = service._authority.remember('Synthetic inventory row.', 'fixture')
        boundary = {**row, 'id': 'a' * 64, 'content': 'é' * 4096, 'source': 'é' * 256,
                    'updated_at': '2026-01-01T00:00:00.' + '0' * 43 + 'Z',
                    'entities': [f'entity-{i}' for i in range(16)], 'revision': 2**31 - 1}
        malformed = (
            ('id', 'not-a-native-id'), ('id', 'a' * 31), ('id', 'a' * 65), ('id', 'A' * 32),
            ('id', 'a' * 32 + '\n'), ('content', boundary['content'] + 'é'),
            ('source', boundary['source'] + 'é'), ('updated_at', boundary['updated_at'] + 'Z'),
            ('entities', [*boundary['entities'], 'extra']), ('revision', 2**31),
            ('category', 'invented'), ('category', 'operational'),
        )
        response_page = {'results': [boundary], 'next_offset': None}

        async def app(scope, receive, send):
            await JSONResponse({'result': response_page})(scope, receive, send)

        with patch('adapters.opensearch_json_client.create_app', return_value=app):
            async with OpenSearchJsonClient(service, registry, 'synthetic-token', enable_browse=True) as client:
                self.assertEqual(await client.browse(), response_page)
                for case, (key, value) in enumerate(malformed):
                    response_page['results'] = [{**boundary, key: value}]
                    with self.subTest(case=case, field=key), self.assertRaisesRegex(
                        AuthorityClientError, 'refused or unconfirmed',
                    ):
                        await client.browse()
                response_page['results'] = [{**row, 'id': 'a' * 32}]
                self.assertEqual(await client.browse(), response_page)

            operational = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), *service.scope, operational=True)
            operational.initialize()
            operational_service = OpenSearchService(operational)
            response_page['results'] = [operational.remember('Synthetic operational row.', 'fixture', 'operational')]
            async with OpenSearchJsonClient(
                operational_service, registry, 'synthetic-token', enable_browse=True,
            ) as client:
                self.assertEqual(await client.browse(), response_page)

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

    async def test_browse_saturation_holds_through_worker_completion(self):
        client, service, registry, _ = self.boundary_fixture(max_requests=1, body_timeout=0.05, enable_browse=True)
        assert isinstance(service.dispatch, Mock) and isinstance(registry._enumerate, Mock)
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def blocking_dispatch(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise RuntimeError('test did not release worker')
            return {'results': [], 'next_offset': None}

        service.dispatch.side_effect = blocking_dispatch

        async def post():
            return await client.post('/v1/dispatch', headers={'Authorization': 'Bearer synthetic-token'},
                                     json={'operation': 'browse', 'args': {}})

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
