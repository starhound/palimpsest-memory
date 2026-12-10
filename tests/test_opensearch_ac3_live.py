"""Live AC3 checks on a disposable OpenSearch node.

Covers native revision-scoped retention and the explicit SQLite-global document
recall mode. Each test creates unique owned indexes and removes them; no
production or configured index is used.
"""
import base64
import hashlib
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments
from palimpsest.opensearch_revision import select_retained_revision
from palimpsest.revision_retention_migration import (
    native_plan,
    plan,
    read_native_target,
)
from palimpsest.service import Service
from palimpsest.sqlite_opensearch_migration import deterministic_id
from palimpsest.store import Store
from tests.retention_fixtures import repair_verified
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

    def test_suppressed_tip_leaves_predecessor_recallable_and_release_restores_it(self):
        authority = OpenSearchAuthority(self.backend('authority'), Embeddings(),
                                        'ac3-live', 'workspace')
        authority.initialize()
        self.assertEqual(authority.revision_retention_generation,
                         'palimpsest-authority-revision-retention-v1')
        first = 'Copper Orchid first live scope revision'
        second = 'Silver Orchid second live scope revision'
        ident = authority.remember(first, 'fixture', request_id='live-scope-create',
                                   t_valid='2026-01-01T00:00:00Z')['id']
        authority.correct(ident, second, 'fixture', 1, request_id='live-scope-correct',
                          t_valid='2026-02-01T00:00:00Z')
        authority.set_revision_retention(ident, 2, '2026-02-05T00:00:00Z', 'suppress',
                                         expected_revision=2)
        preview = authority.revision_retention_preview('2026-02-06T00:00:00Z')
        self.assertEqual(authority.revision_retention_execute(
            preview['now'], preview['policy_version'], preview['preview_hash'], True,
            'live-scope-suppress')['counts'],
            {'suppressed': 1, 'deleted': 0, 'expected': 1})
        with patch('palimpsest.opensearch_authority._now',
                   return_value='2026-02-06T00:00:00Z'):
            self.assertEqual(authority.search('Silver Orchid'), [])
            point = authority.search('Copper Orchid', as_of='2026-01-15T00:00:00Z')
            interval = authority.search('Copper Orchid', overlap_start='2026-01-01T00:00:00Z',
                                        overlap_end='2026-02-01T00:00:00Z')
        self.assertEqual([(row['revision'], row['content']) for row in point], [(1, first)])
        self.assertEqual([(row['revision'], row['content']) for row in interval], [(1, first)])
        reopened = OpenSearchAuthority(self.backends[-1], Embeddings(), 'ac3-live', 'workspace')
        self.assertEqual(select_retained_revision(reopened, ident, 1)['content_sha256'],
                         hashlib.sha256(first.encode()).hexdigest())
        released = reopened.release_revision_retention(ident, 2, expected_revision=2)
        self.assertEqual(released['revision_status'], 'released')
        with patch('palimpsest.opensearch_authority._now',
                   return_value='2026-02-06T00:00:00Z'):
            self.assertEqual([row['revision'] for row in reopened.search('Silver Orchid')], [2])

    def test_native_retention_readback_binds_a_real_index_identity(self):
        env = patch.dict(os.environ, {'PALIMPSEST_EMBEDDING_ENABLED': '0',
                                      'PALIMPSEST_LANGFUSE_ENABLED': '0'})
        env.start()
        self.addCleanup(env.stop)
        directory = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(directory.cleanup)
        local = Store(Path(directory.name) / 'memory.db', namespace='ac3-live', workspace='workspace')
        service = Service(local)
        owner = Identity('owner', 'deploy', 'workspace')
        row = service.dispatch('remember', {'content': 'Copper Orchid source root',
                                            'source': 'user', 'visibility': 'private'},
                               principal=owner)
        repair_verified(service, row, owner)
        tip = service.dispatch('correct', {'id': row['id'], 'content': 'Copper Orchid source tip',
                                           'source': 'user'}, principal=owner)['id']
        service.dispatch('set_retention', {'fact_id': tip, 'expires_at': '2026-02-05T00:00:00Z',
                                           'policy': 'suppress'}, principal=owner)
        report = plan(Path(directory.name) / 'memory.db', namespace='ac3-live',
                      workspace='workspace')
        self.assertEqual(report['status'], 'refused')

        authority = OpenSearchAuthority(self.backend('authority'), Embeddings(),
                                        'ac3-live', 'workspace')
        authority.initialize()
        native_id = deterministic_id(local.health()['database_identity'], 'ac3-live',
                                     'workspace', row['id'])
        saved = authority._active('Copper Orchid source root', 'fixture', 'general', 1,
                                  hashlib.sha256(b'Copper Orchid source root').hexdigest(),
                                  valid_from='2026-01-01T00:00:00Z')
        authority._write(native_id, saved)
        authority.correct(native_id, 'Copper Orchid source tip', 'fixture', 1,
                          t_valid='2026-02-01T00:00:00Z')
        authority.set_revision_retention(native_id, 2, '2026-02-05T00:00:00Z', 'suppress',
                                         expected_revision=2)
        native = native_plan(report, authority=authority)
        self.assertEqual(native['target']['cluster_uuid'],
                         authority.identity()['cluster_uuid'])
        readback = read_native_target(native, authority)
        self.assertEqual(readback['status'], 'verified')
        self.assertEqual([(entry['fact_id'], entry['revision'], entry.get('policy'))
                          for entry in readback['items'][0]['revisions']],
                         [(row['id'], 1, None), (tip, 2, 'suppress')])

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

    def test_shipped_helper_wires_owner_scoped_sqlite_global_recall(self):
        from adapters.palimpsest_mcp_http import _authority_memory_documents

        authority = OpenSearchAuthority(self.backend('authority'), Embeddings(),
                                        'ac3-live', 'workspace')
        authority.initialize()
        # The helper copies the store backend onto this registered concrete index.
        documents = self.backend('documents')
        docs = _authority_memory_documents(
            authority, documents.index, compatibility_mode='sqlite-global-v1',
            recall_authority=authority)
        docs.initialize()
        other = {'agent': 'mara', 'deployment': 'main', 'workspace': 'workspace',
                 'role': 'read-write'}

        def sync(text, revision, principal=_OWNER):
            raw = text.encode()
            return docs.sync('MEMORY.md', base64.b64encode(raw).decode(),
                             hashlib.sha256(raw).hexdigest(), revision, principal=principal)

        sync('Copper Orchid shipped alpha\n\nCopper Orchid shipped beta\n', 0)
        sync('Copper Orchid shipped alpha\n\nCopper Orchid shipped beta\n', 0, other)
        self.assertEqual(sorted(row['content'] for row in authority.browse()['results']),
                         ['Copper Orchid shipped alpha', 'Copper Orchid shipped alpha',
                          'Copper Orchid shipped beta', 'Copper Orchid shipped beta'])
        sync('Copper Orchid shipped alpha\n\nCopper Orchid shipped gamma\n', 1)
        sync('', 1, other)
        rows = sorted((row['content'], row['source'], row['category'])
                      for row in authority.browse()['results'])
        self.assertEqual(rows, [
            ('Copper Orchid shipped alpha', 'document:MEMORY.md', 'general'),
            ('Copper Orchid shipped gamma', 'document:MEMORY.md', 'general'),
        ])
        self.assertEqual(docs.document('MEMORY.md', principal=_OWNER)['content'],
                         'Copper Orchid shipped alpha\n\nCopper Orchid shipped gamma\n')


if __name__ == '__main__':
    unittest.main()
