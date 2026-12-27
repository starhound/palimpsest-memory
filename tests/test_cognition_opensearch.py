from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from urllib.error import URLError
from urllib.response import addinfourl
from unittest.mock import patch


class OpenSearchCognition(unittest.TestCase):
    def test_snapshot_times_filter_at_final_cutoff_and_bind_revision(self):
        from datetime import datetime, timezone
        from hashlib import sha256

        from palimpsest.cognition import Authority, _Unavailable

        source = Authority('http://127.0.0.1:15301/mcp', 'demo', 'desk', 'r' * 32, exact_bridge=True)
        start = '2020-01-01T00:00:00Z'
        end = '2021-01-01T00:00:00Z'
        before = datetime(2020, 6, 1, tzinfo=timezone.utc)
        cutoff = datetime(2021, 1, 1, tzinfo=timezone.utc)

        def inspect(ident):
            return dict(id=ident, namespace='demo', workspace='desk', revision=1, status='active',
                        conflict_status=None, category='fact', source='user', content=ident, updated_at=start)

        def select(ident, *, revision):
            self.assertEqual(revision, 1)
            return dict(inspect(ident), content_sha256=sha256(ident.encode()).hexdigest(),
                        t_valid=start, t_invalid=end if ident == 'ending' else None)

        with (patch.object(source._client, 'cognition_identity', return_value='fixture'),
              patch.object(source._client, 'inspect', side_effect=inspect),
              patch.object(source._client, 'select_retained_revision', side_effect=select) as retained,
              patch('palimpsest.cognition.datetime') as clock):
            clock.now.side_effect = [before, before, cutoff]
            scope, rows, times = source.snapshot_times(['ending', 'kept'], partial=True)
            self.assertEqual([r['id'] for r in rows], ['kept'])
            self.assertEqual(times, {'kept': {'occurred_at': start, 'expires_at': None}})
            clock.now.side_effect = [before, cutoff]
            with self.assertRaises(_Unavailable):
                source.snapshot_times(['ending'])
            clock.now.side_effect = None
            clock.now.return_value = before
            self.assertEqual(source.snapshot(['kept']), (scope, rows))
            retained.side_effect = None
            record = select('kept', revision=1)
            retained.return_value = dict(record, t_invalid=end)
            _, revised, times = source.snapshot_times(['kept'])
            self.assertNotEqual(rows[0]['revision'], revised[0]['revision'])
            self.assertEqual(times['kept']['expires_at'], end)
            for invalid in (dict(t_valid=None), dict(t_invalid='malformed'), dict(revision=2)):
                retained.return_value = dict(record, **invalid)
                with self.assertRaises(_Unavailable):
                    source.snapshot_times(['kept'], partial=True)

    def test_missing_or_withdrawn_exact_metadata_never_reads_a_record(self):
        try:
            from mcp.server.fastmcp import FastMCP  # noqa: F401
        except ImportError:
            self.skipTest('MCP 1.x is required')
        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.cognition import Authority
        from palimpsest.cognition_bridge import Bridge
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from starlette.testclient import TestClient
        from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

        authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'demo', 'desk')
        authority.initialize()
        ident = authority.remember('Paper label release version one.', 'user')['id']
        read, write = 'r' * 32, 'w' * 32
        endpoint = 'http://127.0.0.1:15301/mcp'
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for exact in (False, True):
            with self.subTest(exact=exact):
                app = create_authority_app(authority, AuthorityCredentials(read, write, 'desk'),
                                           enable_exact_revision_metadata=exact)
                source = Authority(endpoint, 'demo', 'desk', read, exact_bridge=True)
                calls = []
                state = {"withdraw": False}
                broker = Bridge(base / 'absent')
                with TestClient(app, base_url=endpoint, client=('127.0.0.1', 12345)) as transport:
                    def local(request, *, timeout, calls=calls, state=state, transport=transport):
                        payload = json.loads(request.data)
                        name = payload.get('params', {}).get('name', payload['method'])
                        calls.append(name)
                        response = transport.post(request.full_url, headers=dict(request.header_items()),
                                                  content=request.data)
                        headers = Message()
                        headers['Content-Type'] = response.headers['content-type']
                        data = response.content
                        if name == 'tools/list' and state['withdraw']:
                            self.assertIn('memory_select_retained_revision', data.decode())
                            data = data.replace(b'memory_select_retained_revision', b'memory_removed_retained_revision')
                        return addinfourl(BytesIO(data), headers, endpoint, response.status_code)

                    with patch.object(source._client._opener, 'open', side_effect=local):
                        result = broker.call(source, 'browser', 'status', {}, lambda: True)
                        self.assertEqual(result['state'], 'needs_configuration')
                        self.assertEqual(calls, [])
                        result = broker.call(source, 'browser', 'preview', {'query': 'paper'}, lambda: True)
                        if not exact:
                            self.assertEqual(result, {'state': 'needs_configuration', 'reason': 'exact_metadata_unavailable'})
                            self.assertEqual(calls, ['memory_health'])
                        else:
                            self.assertEqual(result['refs'][0]['id'], ident)
                            self.assertIn('memory_select_retained_revision', calls)
                            self.assertLess(calls.index('tools/list'), calls.index('memory_inspect'))
                            handle = result['handle']
                            state['withdraw'] = True
                            calls.clear()
                            view = broker.call(source, 'browser', 'view', {'handle': handle, 'operation': 'refs',
                                               'args': {}}, lambda: True)
                            self.assertEqual(view, {'status': 'selection_unavailable'})
                            self.assertEqual(calls, ['memory_health', 'tools/list'])
                self.assertEqual(list(base.iterdir()), [])


_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')


@unittest.skipUnless(_PORT, 'requires an explicit disposable loopback OpenSearch port')
class LiveOpenSearchCognitionTests(unittest.TestCase):
    def setUp(self):
        from palimpsest.native_search_backends import NativeOpenSearchVectorStore
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from tests.test_opensearch_authority import Embeddings

        if not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        self.index = 'palimpsest-cognition-' + uuid.uuid4().hex
        self.backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', self.index, 2)
        identity = self.backend._request('GET', '/', root=True)
        self.assertEqual(identity['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(identity['version']['distribution'], 'opensearch')
        self.addCleanup(self.backend._request, 'DELETE', '', allow_not_found=True)
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'cognition-test', 'synthetic')
        self.store.initialize()

    def test_live_exact_mcp_cognition_selection_scope_correction_and_outage(self):
        from starlette.testclient import TestClient

        from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
        from palimpsest.authority_client import AuthorityClientError
        from palimpsest.cognition import Authority, revalidate_selection

        row = self.store.remember('Synthetic deployment failed and needs correction.', 'fixture')
        read, write = 'read-' + uuid.uuid4().hex, 'write-' + uuid.uuid4().hex
        app = create_authority_app(self.store, AuthorityCredentials(read, write, self.store.workspace),
                                   enable_exact_revision_metadata=True)
        endpoint = f'http://127.0.0.1:{int(_PORT)}/mcp'
        source = Authority(endpoint, self.store.namespace, self.store.workspace, read, exact_bridge=True)
        available = True

        def local(request, *, timeout):
            nonlocal available
            if not available:
                raise URLError('synthetic isolated MCP transport outage')
            response = client.post(request.full_url, headers=dict(request.header_items()), content=request.data)
            headers = Message()
            headers['Content-Type'] = response.headers['content-type']
            return addinfourl(BytesIO(response.content), headers, endpoint, response.status_code)

        with TestClient(app, base_url=endpoint, client=('127.0.0.1', 12346)) as client:
            with patch.object(source._client._opener, 'open', side_effect=local):
                selected = source.select('deployment failed', {'max_ids': 4, 'max_bytes': 4096})
                self.assertEqual([item['id'] for item in selected['refs']], [row['id']])
                self.assertEqual(revalidate_selection(source, selected)['status'], 'ok')
                wrong_scope = Authority(endpoint, self.store.namespace, 'foreign-workspace', read, exact_bridge=True)
                with patch.object(wrong_scope._client._opener, 'open', side_effect=local):
                    with self.assertRaises(AuthorityClientError):
                        wrong_scope.select('deployment failed', {'max_ids': 4, 'max_bytes': 4096})
                self.store.correct(row['id'], 'Synthetic deployment failure corrected.', 'fixture', 1,
                                   request_id='cognition-live-correction')
                self.assertEqual(revalidate_selection(source, selected)['status'], 'selection_changed')
                available = False
                self.assertEqual(revalidate_selection(source, selected)['status'], 'selection_unavailable')
                available = True
                refreshed = source.select('deployment corrected', {'max_ids': 4, 'max_bytes': 4096})
                self.assertEqual([item['id'] for item in refreshed['refs']], [row['id']])
                self.assertEqual(revalidate_selection(source, refreshed)['status'], 'ok')
