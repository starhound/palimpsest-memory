"""Shipped HTTP entry point and native receipt configuration/transport contract."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

from starlette.testclient import TestClient

from adapters import palimpsest_mcp_http
from palimpsest.native_search_backends import NativeOpenSearchVectorStore, _NoRedirect
from palimpsest.opensearch_authority import PREFIX
from palimpsest.opensearch_credentials import OpenSearchCredentialRegistry
from tests.test_opensearch_attribution import CONTENT, KEY, QUERY, SOURCE, Embeddings

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
ORIGIN = f'http://127.0.0.1:{_PORT or 19273}'
CLUSTER = 'palimpsest-authority-contract-test'
NAMESPACE, WORKSPACE = 'synthetic-attribution', 'synthetic-workspace'
RETRIEVE = 'memory_retrieve_with_attribution'
EVENT = 'memory_attribution_receipt'
FEEDBACK = 'memory_attribution_feedback'
CLAIM = 'memory_attribution_feedback_receipt'
TOOLS = {RETRIEVE, EVENT, FEEDBACK, CLAIM}


class CliFixture(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])))
        self.memory = 'palimpsest-attribution-cli-' + uuid4().hex
        self.registry = self.memory + '-credentials'
        self.receipts = self.memory + '-receipts'
        self.key = self.home / 'operator-key'
        self.key.write_bytes(KEY)
        self.key.chmod(0o600)
        self.stack.enter_context(patch.dict(os.environ, {
            'HOME': str(self.home), 'XDG_CONFIG_HOME': str(self.home),
            'XDG_DATA_HOME': str(self.home), 'XDG_CACHE_HOME': str(self.home),
            PREFIX + 'URL': ORIGIN, PREFIX + 'INDEX': self.memory,
            PREFIX + 'DIMENSION': '2', PREFIX + 'AUTH_MODE': 'none',
            'REMOTE_GPU_EMBEDDING_URL': ORIGIN + '/unused-embedding-fixture',
            'REMOTE_GPU_EMBEDDING_MODEL': Embeddings.model_id,
        }, clear=True))
        self.stack.enter_context(patch('sqlite3.connect', side_effect=AssertionError('no SQLite fallback')))
        self.stack.enter_context(patch(
            'palimpsest.opensearch_authority.RemoteGPUEmbeddingProvider.from_environment',
            return_value=Embeddings(),
        ))

    def cli(self, *args, authority=True, native=True):
        argv = ['palimpsest-mcp-http', '--namespace', NAMESPACE, '--workspace', WORKSPACE]
        if authority:
            argv += ['--storage-backend', 'opensearch']
        if native:
            argv += ['--credential-registry-index', self.registry]
        with patch.object(sys, 'argv', argv + list(args)):
            return palimpsest_mcp_http.main()

    def attribution(self, index=None, key=None):
        return ('--authority-attribution-index', self.receipts if index is None else index,
                '--authority-attribution-key-file', str(self.key if key is None else key))

    def rejected(self, pattern, *args, **kwargs):
        error = io.StringIO()
        with redirect_stderr(error), self.assertRaises(SystemExit) as caught:
            self.cli(*args, **kwargs)
        self.assertEqual(caught.exception.code, 2)
        self.assertRegex(error.getvalue().splitlines()[-1], pattern)
        self.assertNotIn(str(self.home), error.getvalue())
        self.assertNotIn(KEY.hex(), error.getvalue())


class OpenSearchAttributionCliPreflightTests(CliFixture):
    def setUp(self):
        super().setUp()
        self.request = self.stack.enter_context(patch.object(
            NativeOpenSearchVectorStore, '_request', side_effect=AssertionError('preflight must do no HTTP'),
        ))
        self.addCleanup(self.request.assert_not_called)

    def test_requires_paired_flags_and_native_registry(self):
        self.rejected('requires .*opensearch', *self.attribution(), authority=False, native=False)
        self.rejected('requires .*credential-registry-index', *self.attribution(), native=False)
        self.rejected('requires .*attribution-key-file', '--authority-attribution-index', self.receipts)
        self.rejected('requires .*attribution-index', '--authority-attribution-key-file', str(self.key))
        self.rejected('invalid .*index', *self.attribution(index=''))

    def test_offline_receipt_recovery_preflights_roles_and_excludes_serving_modes(self):
        read = ('--read-authority-attribution-receipt', 'a' * 64)
        source = ('--authority-attribution-recovery-source', 'src-cluster', 'src-index', 'src-receipts')
        target = ('--authority-attribution-recovery-target', 'dst-cluster', 'dst-index', 'dst-receipts')
        self.rejected('requires both explicit recovery pins', *read, *source, *self.attribution())
        self.rejected('recovery pins require --read-authority-attribution-receipt', *source)
        self.rejected('requires PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN', *read, *source, *target,
                      *self.attribution())
        with patch.dict(os.environ, {'PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN': 'synthetic-token'}):
            for mode in ('--initialize-authority', '--bootstrap-admin', '--drain-on-exit',
                         '--authority-exact-revision-metadata'):
                self.rejected('cannot initialize, mutate, or serve', *read, *source, *target, mode,
                              *self.attribution())
            self.rejected('invalid attribution receipt handle', read[0], 'not-a-handle', *source, *target,
                          *self.attribution())

    def test_offline_recovery_uses_registry_owner_and_returns_only_requested_receipt(self):
        from types import SimpleNamespace
        from palimpsest.identity import Identity
        from palimpsest.security import AuthenticationError

        source = ('--authority-attribution-recovery-source', 'src-cluster', 'src-index', 'src-receipts')
        target = ('--authority-attribution-recovery-target', 'dst-cluster', 'dst-index', 'dst-receipts')
        handle, claim = 'a' * 64, 'b' * 64
        store = SimpleNamespace(workspace=WORKSPACE)
        token = 'synthetic-native-owner'
        actor = SimpleNamespace(agent='owner', deployment='fixture', workspace=WORKSPACE)
        expected = {'id': claim, 'attribution_id': handle, 'namespace': NAMESPACE, 'workspace': WORKSPACE,
                    'memory_id': 'c' * 32, 'revision': 1, 'usefulness': .75, 'factuality': None}
        args = ('--read-authority-attribution-receipt', handle, '--authority-attribution-feedback-id', claim,
                *source, *target, *self.attribution())
        with (patch.dict(os.environ, {'PALIMPSEST_ATTRIBUTION_RECOVERY_TOKEN': token}),
              patch('palimpsest.opensearch_authority.OpenSearchAuthority.from_environment', return_value=store),
              patch.object(palimpsest_mcp_http, '_credential_registry') as registry,
              patch('palimpsest.opensearch_attribution.OpenSearchRetrievalAttribution.for_recovery_index') as factory,
              patch('uvicorn.run', side_effect=AssertionError('offline only')), redirect_stdout(io.StringIO()) as out):
            registry.return_value.authenticate.return_value = actor
            factory.return_value.feedback_receipt.return_value = expected
            self.assertEqual(self.cli(*args), 0)
            self.assertEqual(json.loads(out.getvalue()), expected)
            registry.return_value.authenticate.assert_called_once_with(token, workspace=WORKSPACE)
            factory.return_value.feedback_receipt.assert_called_once_with(
                handle, claim, principal=Identity(actor.agent, actor.deployment, actor.workspace))
            factory.return_value.attribution_receipt.assert_not_called()
            self.assertEqual(factory.call_args.args[:2], (store, self.receipts))
            self.assertEqual(factory.call_args.kwargs['binding'].source_receipts_name, 'src-receipts')
            factory.reset_mock()
            out.seek(0)
            out.truncate()
            registry.return_value.authenticate.side_effect = AuthenticationError('private fixture detail')
            self.rejected('attribution recovery read failed', *args)
            factory.assert_not_called()
            self.assertEqual(out.getvalue(), '')

    def test_collisions_precede_init_serve_and_admin_bootstrap(self):
        for mode in (('--initialize-authority',), (), ('--bootstrap-admin', '--admin-agent', 'a',
                                                       '--admin-deployment', 'd')):
            for index, other in ((self.memory, ()), (self.memory + '-bsc', ()), (self.registry, ()),
                                 *((self.receipts, ('--authority-' + component + '-index', self.receipts))
                                   for component in ('candidate', 'evidence', 'audit', 'literal-bsc'))):
                with self.subTest(mode=mode, index=index, other=other):
                    self.rejected('distinct attribution index', *mode, *other, *self.attribution(index=index))

    def test_key_rejections_precede_provisioning(self):
        missing = self.home / 'missing'
        symlink, hardlink, fifo = (self.home / name for name in ('symlink', 'hardlink', 'fifo'))
        target = self.home / 'target'
        target.write_bytes(KEY)
        target.chmod(0o600)
        symlink.symlink_to(target)
        hardlink.hardlink_to(target)
        os.mkfifo(fifo, 0o600)
        for path in (missing, symlink, hardlink, fifo, self.home):
            with self.subTest(kind=path.name):
                self.rejected('operator-owned .*32-byte key file', '--initialize-authority',
                              *self.attribution(key=path))
        self.assertFalse(missing.exists())
        self.assertEqual(target.read_bytes(), KEY)
        for mode in (0o640, 0o604, 0o620, 0o601):
            self.key.chmod(mode)
            self.rejected('operator-owned .*32-byte key file', '--initialize-authority', *self.attribution())
        self.key.chmod(0o600)
        with patch('palimpsest.opensearch_attribution.os.geteuid', return_value=self.key.stat().st_uid + 1):
            self.rejected('operator-owned .*32-byte key file', '--initialize-authority', *self.attribution())
        for value in (b'', KEY[:-1], KEY + b'\n', KEY.hex().encode()):
            self.key.write_bytes(value)
            self.rejected('operator-owned .*32-byte key file', '--initialize-authority', *self.attribution())


@unittest.skipUnless(_PORT,
                     'requires the explicitly selected disposable contract cluster')
class OpenSearchAttributionCliTransportTests(CliFixture):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        super().setUp()
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        self.stack.enter_context(patch('palimpsest.native_search_backends.urlopen', opener.open))
        self.memory_backend = self.backend(self.memory)
        self.receipt_backend = self.backend(self.receipts)
        registry_backend = self.backend(self.registry)
        self.cluster_uuid = self.verify_cluster()
        for backend in (self.memory_backend, self.receipt_backend, registry_backend):
            self.assert_missing(backend)
        template = '/_index_template/' + self.memory
        self.stack.callback(self.clean, self.memory_backend, template, root=True)
        self.assertIs(self.memory_backend._request('PUT', template, {
            'index_patterns': [self.memory, self.registry, self.receipts],
            'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)['acknowledged'], True)
        for backend in (self.memory_backend, self.receipt_backend, registry_backend):
            self.stack.callback(self.clean, backend)
        self.native_registry = OpenSearchCredentialRegistry(registry_backend, NAMESPACE, WORKSPACE)

    @staticmethod
    def backend(index):
        return NativeOpenSearchVectorStore(ORIGIN, index, 2, auth_mode='none')

    def verify_cluster(self):
        root = self.memory_backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], CLUSTER)
        self.assertEqual(root['name'], 'disposable-contract-node')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        self.assertTrue(root['cluster_uuid'])
        return root['cluster_uuid']

    def assert_missing(self, backend, path='', **kw):
        self.assertEqual(backend._request('GET', path, allow_not_found=True, **kw)['status'], 404)

    def clean(self, backend, path='', **kw):
        self.assertEqual(self.verify_cluster(), self.cluster_uuid)
        backend._request('DELETE', path, allow_not_found=True, **kw)
        self.assert_missing(backend, path, **kw)

    def initialize(self, *args):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.cli('--initialize-authority', *args), 0)

    def app(self, *args):
        with patch('uvicorn.run') as run:
            self.cli(*args)
        run.assert_called_once()
        self.assertFalse(run.call_args.kwargs['proxy_headers'])
        return TestClient(run.call_args.args[0], base_url='http://127.0.0.1:15300',
                          client=('127.0.0.1', 12345))

    @staticmethod
    def rpc(client, token, method, params):
        headers = {'Accept': 'application/json, text/event-stream'}
        if token is not None:
            headers['Authorization'] = 'Bearer ' + token
        return client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
        })

    def tool(self, client, token, name, *, refused=None, **arguments):
        response = self.rpc(client, token, 'tools/call', {'name': name, 'arguments': arguments})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()['result']
        if refused is not None:
            self.assertIs(result['isError'], True, result)
            self.assertNotIn('structuredContent', result)
            self.assertNotIn(CONTENT, str(result))
            self.assertIn(refused, result['content'][0]['text'])
            return {}
        self.assertIs(result['isError'], False, result)
        if name in ('memory_remember', 'memory_health') and 'structuredContent' not in result:
            part, = result['content']
            self.assertEqual(part['type'], 'text')
            payload = json.loads(part['text'])
            self.assertIsInstance(payload, dict)
            return payload
        return result['structuredContent']

    def inventory(self, client, token):
        response = self.rpc(client, token, 'tools/list', {})
        self.assertEqual(response.status_code, 200, response.text)
        return {item['name']: item for item in response.json()['result']['tools'] if item['name'] in TOOLS}

    def test_shipped_entry_point_initializes_once_and_serves_owned_receipts(self):
        self.initialize()
        self.assert_missing(self.receipt_backend)
        writer, other, reader = ('synthetic-' + name for name in ('owner', 'other', 'reader'))
        owner = self.native_registry.provision('same-agent', 'one', WORKSPACE, 'read-write', token=writer)
        self.native_registry.provision('same-agent', 'two', WORKSPACE, 'read-write', token=other)
        self.native_registry.provision('reader', 'one', WORKSPACE, 'agent', token=reader)
        with self.app() as client:
            self.assertEqual(self.inventory(client, writer), {})
            health = self.tool(client, writer, 'memory_health')
            self.assertNotIn('attribution_point_in_time', health)
            self.assertNotIn('attribution_interval', health)
        self.rejected('attribution index or authority verification failed', *self.attribution())
        self.assert_missing(self.receipt_backend)
        self.initialize(*self.attribution())
        self.initialize(*self.attribution())
        mapping = self.receipt_backend._request('GET', '')[self.receipts]['mappings']['_meta']
        memory_uuid = self.memory_backend._request('GET', '')[self.memory]['settings']['index']['uuid']
        self.assertEqual((mapping['namespace'], mapping['workspace'], mapping['authority_cluster_uuid'],
                          mapping['authority_index_uuid']), (NAMESPACE, WORKSPACE, self.cluster_uuid, memory_uuid))
        self.assertNotIn(KEY.hex(), str(mapping))
        with self.app(*self.attribution()) as client:
            tools = self.inventory(client, writer)
            self.assertEqual(set(tools), TOOLS)
            health = self.tool(client, writer, 'memory_health')
            self.assertIs(health['attribution_point_in_time'], True)
            self.assertIs(health['attribution_interval'], True)
            for name, arguments in ((RETRIEVE, {'query', 'limit', 'negative', 'event', 'as_of',
                                               'overlap_start', 'overlap_end'}),
                                    (EVENT, {'attribution_id'}), (CLAIM, {'attribution_id', 'feedback_id'}),
                                    (FEEDBACK, {'attribution_id', 'usefulness', 'factuality', 'note', 'request_id'})):
                schema = tools[name]['inputSchema']
                self.assertEqual(set(schema['properties']), arguments)
                self.assertIs(schema['additionalProperties'], False)
                self.assertIs(tools[name]['annotations']['readOnlyHint'], name in (EVENT, CLAIM))
            for field in ('as_of', 'overlap_start', 'overlap_end'):
                selector = tools[RETRIEVE]['inputSchema']['properties'][field]
                self.assertEqual({entry['type'] for entry in selector['anyOf']}, {'string', 'null'})
                self.assertIsNone(selector['default'])
            for token in (None, 'synthetic-invalid'):
                self.assertEqual(self.rpc(client, token, 'tools/list', {}).status_code, 401)
            row = self.tool(client, writer, 'memory_remember', content=CONTENT, source=SOURCE, category='fact')
            self.tool(client, reader, RETRIEVE, query=QUERY, refused='write credential required')
            self.tool(client, writer, RETRIEVE, query=QUERY, as_of='null', refused='explicit UTC offset')
            point = self.tool(client, writer, RETRIEVE, query=QUERY, as_of='2000-01-14T19:00:00-05:00')
            self.assertEqual((point['as_of'], point['attributions']), ('2000-01-15T00:00:00Z', []))
            for field in ('principal', 'actor', 'workspace', 'namespace'):
                self.tool(client, writer, RETRIEVE, query=QUERY, **{field: 'spoof'},
                          refused='unsupported memory operation or arguments')
            self.assertEqual(self.receipt_backend._request('GET', '/_count')['count'], 0)
            item, = self.tool(client, writer, RETRIEVE, query=QUERY)['attributions']
            self.assertEqual(item['content'], CONTENT)
            event = item['attribution']
            self.assertEqual(event['memory_id'], row['id'])
            aid = event['id']
            self.tool(client, other, EVENT, attribution_id=aid, refused='memory unavailable or invalid arguments')
            self.tool(client, other, EVENT, attribution_id='f' * 64,
                      refused='memory unavailable or invalid arguments')
            self.tool(client, reader, FEEDBACK, attribution_id=aid, refused='write credential required')
            self.tool(client, other, FEEDBACK, attribution_id=aid, refused='memory unavailable or invalid arguments')
            args = {'attribution_id': aid, 'note': 'synthetic-note', 'request_id': 'synthetic-request'}
            with self.assertLogs('palimpsest.authority.audit', level='WARNING') as logs:
                feedback = self.tool(client, writer, FEEDBACK, **args)
            self.assertEqual([json.loads(record.getMessage())['phase'] for record in logs.records],
                             ['started', 'confirmed'])
            for private in (*args.values(), feedback['id'], writer):
                self.assertNotIn(private, '\n'.join(logs.output))
            self.assertEqual(self.tool(client, writer, FEEDBACK, **args), feedback)
            self.tool(client, other, CLAIM, attribution_id=aid, feedback_id=feedback['id'],
                      refused='memory unavailable or invalid arguments')
        self.assertEqual(self.receipt_backend._request('GET', '/_count')['count'], 2)
        self.assertEqual(self.memory_backend._request('GET', '/_count')['count'], 1)
        admin = self.native_registry.provision('operator', 'offline', WORKSPACE, 'admin', token='synthetic-admin')
        rotated = self.native_registry.rotate(owner['credential_id'], actor=self.native_registry.authenticate(admin['token']))
        with self.app(*self.attribution()) as client:
            self.assertEqual(self.rpc(client, writer, 'tools/list', {}).status_code, 401)
            writer = rotated['token']
            self.assertEqual(self.tool(client, writer, EVENT, attribution_id=aid), event)
            self.assertEqual(self.tool(client, writer, CLAIM, attribution_id=aid, feedback_id=feedback['id']), feedback)
            self.assertEqual(self.tool(client, writer, FEEDBACK, **args), feedback)
            self.assertEqual(self.tool(client, writer, RETRIEVE, query=QUERY)['attributions'], [item])
        self.key.write_bytes(b'x' * 32)
        self.rejected('attribution index or authority verification failed', *self.attribution())
        self.rejected('attribution index initialization failed', '--initialize-authority', *self.attribution())
        self.assertEqual(self.receipt_backend._request('GET', '/_count')['count'], 2)
        self.assertEqual(self.receipt_backend._request('GET', '')[self.receipts]['mappings']['_meta'], mapping)
