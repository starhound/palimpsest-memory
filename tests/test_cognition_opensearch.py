from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.response import addinfourl


class OpenSearchCognition(unittest.TestCase):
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
                withdraw = False
                broker = Bridge(base / 'absent')
                with TestClient(app, base_url=endpoint, client=('127.0.0.1', 12345)) as transport:
                    def local(request, *, timeout):
                        payload = json.loads(request.data)
                        name = payload.get('params', {}).get('name', payload['method'])
                        calls.append(name)
                        response = transport.post(request.full_url, headers=dict(request.header_items()),
                                                  content=request.data)
                        headers = Message()
                        headers['Content-Type'] = response.headers['content-type']
                        data = response.content
                        if name == 'tools/list' and withdraw:
                            self.assertIn('memory_select_retained_revision', data.decode())
                            data = data.replace(b'memory_select_retained_revision', b'memory_removed_retained_revision')
                        return addinfourl(BytesIO(data), headers, endpoint, response.status_code)

                    with patch.object(source._client._opener, 'open', side_effect=local):
                        state = broker.call(source, 'browser', 'status', {}, lambda: True)
                        self.assertEqual(state['state'], 'needs_configuration')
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
                            withdraw = True
                            calls.clear()
                            view = broker.call(source, 'browser', 'view', {'handle': handle, 'operation': 'refs',
                                               'args': {}}, lambda: True)
                            self.assertEqual(view, {'status': 'selection_unavailable'})
                            self.assertEqual(calls, ['memory_health', 'tools/list'])
                self.assertEqual(list(base.iterdir()), [])
