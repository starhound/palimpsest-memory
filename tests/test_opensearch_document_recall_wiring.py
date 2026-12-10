"""The shipped OpenSearch MCP path wires SQLite-global document recall.

These tests drive ``adapters.palimpsest_mcp_http._authority_memory_documents``
and the shipped CLI boundary rather than constructing ``OpenSearchMemoryDocuments``
directly, so a mode reachable only by direct constructor use cannot pass.
"""
import base64
import hashlib
import subprocess
import sys
import unittest
from pathlib import Path

from adapters.palimpsest_mcp_http import _authority_memory_documents
from palimpsest.native_search_backends import NativeOpenSearchVectorStore
from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture

ROOT = Path(__file__).resolve().parents[1]
OWNER = {'agent': 'hermes', 'deployment': 'main', 'workspace': 'workspace', 'role': 'read-write'}


class ShippedMemoryDocumentWiringTests(unittest.TestCase):
    def setUp(self):
        self.documents_backend = OpenSearchFixture()
        self.documents_backend.index = 'memory-documents-fixture'
        authority_backend = OpenSearchFixture()
        authority_backend.index = 'authority-fixture'
        self.authority = OpenSearchAuthority(authority_backend, Embeddings(), 'team', 'workspace')
        self.authority.initialize()
        self.store = type('StoreStub', (), {
            'namespace': 'team', 'workspace': 'workspace',
            'backend': NativeOpenSearchVectorStore('http://127.0.0.1:1', 'authority-fixture', 2),
        })()

    def shipped(self, **kwargs):
        documents = _authority_memory_documents(
            self.store, self.documents_backend.index, **kwargs)
        # Drive the real shipped object over the in-memory protocol fixture.
        documents.backend._request = self.documents_backend._request
        documents.initialize()
        return documents

    def sync(self, documents, text, revision):
        raw = text.encode()
        return documents.sync('MEMORY.md', base64.b64encode(raw).decode(),
                              hashlib.sha256(raw).hexdigest(), revision, principal=OWNER)

    def recall(self):
        return sorted((row['content'], row['source'], row['category'])
                      for row in self.authority.browse(limit=25)['results'])

    def test_shipped_helper_defaults_to_owner_private_documents(self):
        documents = self.shipped()
        self.assertIsNone(documents.compatibility_mode)
        self.assertIsNone(documents.recall_authority)
        self.sync(documents, 'Copper Orchid private\n', 0)
        self.assertEqual(self.recall(), [])

    def test_shipped_helper_enables_sqlite_global_document_recall(self):
        documents = self.shipped(compatibility_mode='sqlite-global-v1',
                                 recall_authority=self.authority)
        self.assertEqual(documents.compatibility_mode, 'sqlite-global-v1')
        self.assertIs(documents.recall_authority, self.authority)
        self.sync(documents, 'Copper Orchid alpha\n\nCopper Orchid beta\n', 0)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
            ('Copper Orchid beta', 'document:MEMORY.md', 'general'),
        ])
        self.sync(documents, 'Copper Orchid alpha\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
        ])
        self.sync(documents, '', 2)
        self.assertEqual(self.recall(), [])

    def test_shipped_helper_requires_the_recall_authority_for_the_mode(self):
        with self.assertRaisesRegex(ValueError, 'recall authority'):
            _authority_memory_documents(self.store, self.documents_backend.index,
                                        compatibility_mode='sqlite-global-v1')

    def test_shipped_helper_rejects_a_mismatched_recall_authority_scope(self):
        with self.assertRaisesRegex(ValueError, 'scope'):
            _authority_memory_documents(self.store, self.documents_backend.index,
                                        compatibility_mode='sqlite-global-v1',
                                        recall_authority='not-an-authority')

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, 'adapters/palimpsest_mcp_http.py', *args],
            cwd=ROOT, capture_output=True, text=True, timeout=60)

    def test_cli_recognizes_the_compatibility_flag_and_requires_the_document_index(self):
        completed = self.cli('--authority-memory-documents-compatibility', 'sqlite-global-v1')
        self.assertEqual(completed.returncode, 2, completed.stderr[-400:])
        self.assertNotIn('unrecognized arguments', completed.stderr)
        self.assertIn('requires --authority-memory-documents-index', completed.stderr)

    def test_cli_rejects_an_unknown_compatibility_mode(self):
        completed = self.cli('--authority-memory-documents-index', 'memdocs',
                             '--authority-memory-documents-compatibility', 'sqlite-global-v2')
        self.assertEqual(completed.returncode, 2, completed.stderr[-400:])
        self.assertIn('invalid choice', completed.stderr)

    def test_cli_rejects_the_mode_without_the_opensearch_backend(self):
        completed = self.cli('--storage-backend', 'sqlite',
                             '--authority-memory-documents-index', 'memdocs',
                             '--authority-memory-documents-compatibility', 'sqlite-global-v1')
        self.assertEqual(completed.returncode, 2, completed.stderr[-400:])
        self.assertNotIn('unrecognized arguments', completed.stderr)
        self.assertIn('requires --storage-backend opensearch', completed.stderr)


if __name__ == '__main__':
    unittest.main()
