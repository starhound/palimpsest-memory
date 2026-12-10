"""Wire coverage for the shared current-inventory subset, not API equivalence."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class NativeBrowseParityTests(unittest.TestCase):
    def test_reader_pages_current_scoped_inventory_without_fallback(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]))
        self.enterContext(patch.dict(os.environ, {'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
                                                 'PALIMPSEST_EMBEDDING_ENABLED': '0', 'LANGFUSE_ENABLED': '0'}))
        sqlite = Store(Path(tmp) / 'browse.sqlite3', namespace='vm', workspace='default')
        backend = OpenSearchFixture()
        embeddings = Embeddings()
        native = OpenSearchAuthority(backend, embeddings, 'vm', 'default')
        native.initialize()
        ids = {}
        for day, label in enumerate(('Amber', 'Birch', 'Cedar', 'Dogwood'), 1):
            timestamp = f'2026-01-{day:02d}T00:00:00Z'
            content = f'{label} is a synthetic inventory record.'
            with (patch.object(sqlite, '_now', return_value=timestamp),
                  patch('palimpsest.opensearch_authority._now', return_value=timestamp)):
                local = sqlite.remember(content, 'fixture')
                remote = native.remember(content, 'fixture')
                ids[remote['id']] = local['id']
                if label == 'Dogwood':
                    sqlite.forget(local['id'])
                    native.forget(remote['id'], remote['revision'])

        # A separate workspace has its own SQLite view. The native fixture models
        # a foreign hit candidate in the same physical index.
        foreign = Store(Path(tmp) / 'browse.sqlite3', namespace='vm', workspace='foreign')
        foreign.remember('Synthetic foreign inventory record.', 'fixture')
        foreign_id = 'f' * 32
        exemplar = backend.documents[next(iter(ids))]
        backend.documents[foreign_id] = {**exemplar, '_id': foreign_id, '_source': {
            **exemplar['_source'], 'workspace': 'foreign', 'updated_at': '2026-02-01T00:00:00Z',
        }}

        fields = ('id', 'content', 'category', 'status', 'workspace')
        # Compare unchanged records with distinct timestamps only: SQLite lists
        # by creation time and has no offset/continuation contract of its own.
        ordered = sorted(sqlite.list_facts(), key=lambda row: row['created_at'], reverse=True)
        self.assertEqual([row['content'].split()[0] for row in ordered], ['Cedar', 'Birch', 'Amber'])
        expected = [{key: row[key] for key in fields} for row in ordered]

        reader = 'synthetic-browse-parity-reader-token'
        writer = 'synthetic-browse-parity-writer-token'
        app = create_authority_app(native, AuthorityCredentials(reader, writer, 'default'))
        self.enterContext(patch('sqlite3.connect', side_effect=AssertionError('native SQLite fallback')))
        self.enterContext(patch.object(embeddings, 'embed', side_effect=AssertionError('browse embedded text')))
        request = self.enterContext(patch.object(backend, '_request', wraps=backend._request))
        client = self.enterContext(TestClient(app, base_url='http://127.0.0.1:15301',
                                              client=('127.0.0.1', 12345)))

        def rpc(method, params):
            response = client.post('/mcp', headers={'Accept': 'application/json, text/event-stream',
                                                   'Authorization': f'Bearer {reader}'},
                                   json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()['result']

        tools = rpc('tools/list', {})['tools']
        self.assertIs(next(tool for tool in tools if tool['name'] == 'memory_browse')['annotations']['readOnlyHint'], True)
        for offset, next_offset in ((0, 2), (2, None), (4, None)):
            with self.subTest(offset=offset):
                request.reset_mock()
                result = rpc('tools/call', {'name': 'memory_browse', 'arguments': {'limit': 2, 'offset': offset}})
                self.assertFalse(result.get('isError', False), result)
                text, = result['content']
                self.assertEqual(text['type'], 'text')
                page = json.loads(text['text'])
                self.assertEqual(set(page), {'results', 'next_offset'})
                self.assertEqual(page['next_offset'], next_offset)
                rows = [{key: ids[row[key]] if key == 'id' else row[key] for key in fields}
                        for row in page['results']]
                self.assertEqual(rows, expected[offset:offset + 2])
                searches = [call.args[2] for call in request.call_args_list if call.args[1].startswith('/_search?')]
                self.assertEqual([(body['from'], body['size']) for body in searches], [(offset, 3)])
                readbacks = [call for call in request.call_args_list if call.args[1].startswith('/_mget?')]
                self.assertEqual(len(readbacks), int(bool(rows)))
                if rows:
                    self.assertIn('realtime=true', readbacks[0].args[1])
                    self.assertEqual([ids[ident] for ident in readbacks[0].args[2]['ids']],
                                     [row['id'] for row in rows])
                self.assertTrue(all(call.args[0] == 'GET' or (
                    call.args[0] == 'POST' and call.args[1].startswith(('/_search?', '/_mget?'))
                ) for call in request.call_args_list))

        for window in ({'limit': 26}, {'offset': 1001}, {'limit': True}):
            with self.subTest(window=window):
                request.reset_mock()
                result = rpc('tools/call', {'name': 'memory_browse', 'arguments': window})
                self.assertTrue(result['isError'], result)
                request.assert_not_called()
