"""Live AC3 checks on a disposable OpenSearch node.

Covers native revision-scoped retention and the explicit SQLite-global document
recall mode. Each test creates unique owned indexes and removes them; no
production or configured index is used.
"""
import base64
import hashlib
import os
import unittest
import uuid

from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments
from tests.test_opensearch_authority import Embeddings

_PORT = os.environ.get('PALIMPSEST_TEST_OPENSEARCH_PORT')
_OWNER = {'agent': 'hermes', 'deployment': 'main', 'workspace': 'workspace', 'role': 'read-write'}


@unittest.skipUnless(_PORT, 'requires an explicit disposable loopback OpenSearch port')
class LiveAc3RetentionAndDocumentTests(unittest.TestCase):
    def setUp(self):
        if not _PORT or not _PORT.isascii() or not _PORT.isdecimal() or not 1 <= int(_PORT) <= 65535:
            self.fail('PALIMPSEST_TEST_OPENSEARCH_PORT must be a TCP port')
        self.backends = []
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        first = None
        for backend in reversed(self.backends):
            try:
                backend._request('DELETE', '', allow_not_found=True)
            except Exception as exc:
                first = first or exc
        if first is not None:
            raise first

    def backend(self, suffix):
        name = 'palimpsest-ac3-' + uuid.uuid4().hex + '-' + suffix
        backend = NativeOpenSearchVectorStore(f'http://127.0.0.1:{int(_PORT)}', name, 2,
                                              auth_mode='none', timeout=30)
        template = '/_index_template/' + name
        self.addCleanup(backend._request, 'DELETE', template, root=True, allow_not_found=True)
        result = backend._request('PUT', template, {
            'index_patterns': [name],
            'template': {'settings': {'number_of_replicas': 0}},
        }, root=True)
        self.assertEqual(result.get('acknowledged'), True)
        root = backend._request('GET', '/', root=True)
        self.assertEqual(root['cluster_name'], 'palimpsest-authority-contract-test')
        self.assertEqual(root['version']['distribution'], 'opensearch')
        self.backends.append(backend)
        return backend

    def test_revision_scoped_delete_redacts_one_revision_on_a_real_index(self):
        authority = OpenSearchAuthority(self.backend('authority'), Embeddings(),
                                        'ac3-live', 'workspace')
        authority.initialize()
        first = 'Copper Orchid first live revision'
        ident = authority.remember(first, 'fixture', request_id='live-revision-create',
                                   t_valid='2026-01-01T00:00:00Z')['id']
        authority.correct(ident, 'Silver Orchid second live revision', 'fixture', 1,
                          request_id='live-revision-correct',
                          t_valid='2026-02-01T00:00:00Z')
        authority.set_revision_retention(ident, 1, '2026-02-05T00:00:00Z', 'delete',
                                         expected_revision=2)
        preview = authority.revision_retention_preview('2026-02-06T00:00:00Z')
        self.assertEqual(preview['items'], [{'id': ident, 'revision': 1,
                                             'expires_at': '2026-02-05T00:00:00Z',
                                             'policy': 'delete'}])
        result = authority.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'live-revision-delete')
        self.assertEqual(result['counts'], {'deleted': 1, 'suppressed': 0, 'expected': 1})
        reopened = OpenSearchAuthority(self.backends[-1], Embeddings(), 'ac3-live', 'workspace')
        self.assertEqual(reopened.search('Silver Orchid')[0]['revision'], 2)
        self.assertEqual(reopened.search('Copper Orchid', as_of='2026-01-15T00:00:00Z'), [])
        history = reopened.inspect(ident)['history'][0]
        self.assertTrue(history['redacted'])
        self.assertNotIn('content', history)

    def test_sqlite_global_document_recall_replaces_and_withdraws_real_entries(self):
        authority = OpenSearchAuthority(self.backend('authority'), Embeddings(),
                                        'ac3-live', 'workspace')
        authority.initialize()
        docs = OpenSearchMemoryDocuments(self.backend('documents'), 'ac3-live', 'workspace',
                                         recall_authority=authority,
                                         compatibility_mode='sqlite-global-v1')
        docs.initialize()

        def sync(text, revision):
            raw = text.encode()
            return docs.sync('MEMORY.md', base64.b64encode(raw).decode(),
                             hashlib.sha256(raw).hexdigest(), revision, principal=_OWNER)

        sync('Copper Orchid alpha\n\nCopper Orchid beta\n', 0)
        self.assertEqual(sorted(row['content'] for row in authority.browse()['results']),
                         ['Copper Orchid alpha', 'Copper Orchid beta'])
        sync('Copper Orchid alpha\n\nCopper Orchid gamma\n', 1)
        self.assertEqual(sorted(row['content'] for row in authority.browse()['results']),
                         ['Copper Orchid alpha', 'Copper Orchid gamma'])
        sync('', 2)
        self.assertEqual(authority.browse()['results'], [])


if __name__ == '__main__':
    unittest.main()
