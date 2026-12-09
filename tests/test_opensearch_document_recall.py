"""Default-off SQLite-global document recall with exact replacement/withdrawal."""
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_revision_retention import FilteredFixture

OWNER = {'agent': 'hermes', 'deployment': 'main', 'workspace': 'workspace', 'role': 'read-write'}


class DocumentRecallTests(unittest.TestCase):
    def setUp(self):
        self.documents_backend = FilteredFixture()
        self.documents_backend.index = 'memory-documents-fixture'
        self.authority_backend = FilteredFixture()
        self.authority_backend.index = 'authority-fixture'
        self.authority = OpenSearchAuthority(self.authority_backend, Embeddings(), 'team', 'workspace')
        self.authority.initialize()
        self.docs = OpenSearchMemoryDocuments(
            self.documents_backend, 'team', 'workspace',
            recall_authority=self.authority, compatibility_mode='sqlite-global-v1')
        self.docs.initialize()

    def sync(self, name, text, revision):
        return self.sync_with(self.docs, name, text, revision)

    def sync_with(self, documents, name, text, revision, principal=OWNER):
        raw = text.encode()
        return documents.sync(name, base64.b64encode(raw).decode(),
                              hashlib.sha256(raw).hexdigest(), revision, principal=principal)

    def second_owner_documents(self):
        documents = OpenSearchMemoryDocuments(
            self.documents_backend, 'team', 'workspace',
            recall_authority=self.authority, compatibility_mode='sqlite-global-v1')
        documents.initialize()
        return documents

    def recall(self):
        rows = self.authority.browse(limit=25)['results']
        return sorted((row['content'], row['source'], row['category']) for row in rows)

    def test_sqlite_global_mode_is_explicit_and_requires_a_distinct_authority(self):
        with self.assertRaisesRegex(ValueError, 'compatibility mode'):
            OpenSearchMemoryDocuments(self.documents_backend, 'team', 'workspace',
                                      compatibility_mode='unknown-v1')
        with self.assertRaisesRegex(ValueError, 'recall authority'):
            OpenSearchMemoryDocuments(self.documents_backend, 'team', 'workspace',
                                      compatibility_mode='sqlite-global-v1')
        with self.assertRaisesRegex(ValueError, 'distinct'):
            OpenSearchMemoryDocuments(self.authority_backend, 'team', 'workspace',
                                      recall_authority=self.authority,
                                      compatibility_mode='sqlite-global-v1')
        with self.assertRaisesRegex(ValueError, 'scope'):
            OpenSearchMemoryDocuments(FilteredFixture(), 'team', 'other',
                                      recall_authority=self.authority,
                                      compatibility_mode='sqlite-global-v1')

    def test_default_mode_keeps_document_entries_out_of_ordinary_recall(self):
        plain = OpenSearchMemoryDocuments(self.documents_backend, 'team', 'workspace')
        plain.initialize()
        raw = b'Copper Orchid default entry\n'
        plain.sync('MEMORY.md', base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest(),
                   0, principal=OWNER)
        self.assertEqual(self.authority.browse()['results'], [])

    def test_global_mode_participates_in_workspace_recall_and_withdraws_old_entries(self):
        self.sync('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid beta\n', 0)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
            ('Copper Orchid beta', 'document:MEMORY.md', 'general'),
        ])
        self.sync('USER.md', 'Copper Orchid user preference\n', 0)
        self.assertIn(('Copper Orchid user preference', 'document:USER.md', 'user_pref'),
                      self.recall())
        # Replacement: beta disappears, gamma appears, alpha and USER.md survive.
        self.sync('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid gamma\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
            ('Copper Orchid gamma', 'document:MEMORY.md', 'general'),
            ('Copper Orchid user preference', 'document:USER.md', 'user_pref'),
        ])
        # Withdrawal: an empty document leaves no ordinary entries for that source.
        self.sync('MEMORY.md', '', 2)
        self.assertEqual(self.recall(), [
            ('Copper Orchid user preference', 'document:USER.md', 'user_pref'),
        ])

    def test_same_snapshot_replay_reconciles_without_new_records(self):
        saved = self.sync('MEMORY.md', 'Copper Orchid stable\n', 0)
        before = dict(self.authority_backend.documents)
        replay = self.sync('MEMORY.md', 'Copper Orchid stable\n', 0)
        self.assertEqual(replay, saved)
        self.assertEqual(self.authority_backend.documents, before)
        self.assertEqual(self.authority.browse()['results'][0]['content'], 'Copper Orchid stable')

    def test_failed_recall_reconciliation_does_not_advance_the_document_and_retry_converges(self):
        self.sync('MEMORY.md', 'Copper Orchid old\n', 0)
        remember = self.authority.remember_derived
        calls = {'n': 0}

        def fail_second(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:
                raise RuntimeError('synthetic recall reconciliation failure')
            return remember(*args, **kwargs)

        with patch.object(self.authority, 'remember_derived', side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, 'synthetic recall reconciliation'):
                self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.docs.document('MEMORY.md', principal=OWNER)['revision'], 1)
        self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid new one', 'document:MEMORY.md', 'general'),
            ('Copper Orchid new two', 'document:MEMORY.md', 'general'),
        ])

    def test_other_owner_withdrawal_preserves_the_first_owner_entries(self):
        other_owner = {'agent': 'mara', 'deployment': 'main', 'workspace': 'workspace',
                       'role': 'read-write'}
        other_docs = self.second_owner_documents()
        self.sync('MEMORY.md', 'Copper Orchid shared\n', 0)
        self.sync_with(other_docs, 'MEMORY.md', 'Copper Orchid shared\n', 0,
                       principal=other_owner)
        self.assertEqual(self.recall(), [
            ('Copper Orchid shared', 'document:MEMORY.md', 'general'),
            ('Copper Orchid shared', 'document:MEMORY.md', 'general'),
        ])
        self.sync_with(other_docs, 'MEMORY.md', '', 1, principal=other_owner)
        # Only owner B's derived entry is withdrawn; A's identical paragraph survives.
        self.assertEqual(self.recall(), [
            ('Copper Orchid shared', 'document:MEMORY.md', 'general'),
        ])
        self.assertEqual(self.docs.document('MEMORY.md', principal=OWNER)['content'],
                         'Copper Orchid shared\n')
        self.assertEqual(other_docs.document('MEMORY.md', principal=other_owner)['content'], '')
        # Withdrawing owner A as well leaves no ordinary recall entries.
        self.sync('MEMORY.md', '', 1)
        self.assertEqual(self.recall(), [])

    def test_failed_document_write_restores_the_previous_recall_snapshot(self):
        self.sync('MEMORY.md', 'Copper Orchid old\n', 0)
        before = self.recall()
        original = self.documents_backend._request

        def fail_write(method, path, body=None, **kwargs):
            if method == 'PUT' and (path.startswith('/_create/') or path.startswith('/_doc/')):
                raise RuntimeError('synthetic document write failure')
            return original(method, path, body, **kwargs)

        with patch.object(self.documents_backend, '_request', side_effect=fail_write):
            with self.assertRaisesRegex(RuntimeError, 'synthetic document write failure'):
                self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.docs.document('MEMORY.md', principal=OWNER)['content'],
                         'Copper Orchid old\n')
        self.assertEqual(self.recall(), before)
        # The old snapshot stays replaceable with the same expected revision.
        self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid new one', 'document:MEMORY.md', 'general'),
            ('Copper Orchid new two', 'document:MEMORY.md', 'general'),
        ])

    def test_removed_paragraph_is_recallable_again_when_re_added(self):
        self.sync('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid beta\n', 0)
        self.sync('MEMORY.md', 'Copper Orchid alpha\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
        ])
        self.sync('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid beta\n', 2)
        self.assertEqual(self.recall(), [
            ('Copper Orchid alpha', 'document:MEMORY.md', 'general'),
            ('Copper Orchid beta', 'document:MEMORY.md', 'general'),
        ])
        self.assertEqual(len(self.authority.browse(limit=25)['results']), 2)

    def test_recall_matches_the_shipped_sqlite_doc_sync_inventory(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        sqlite = Store(Path(directory.name) / 'memory.sqlite3',
                       namespace='team', workspace='workspace')
        snapshots = [
            ('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid beta\n', 0),
            ('USER.md', 'Copper Orchid preference\n', 0),
            ('MEMORY.md', 'Copper Orchid alpha\n\nCopper Orchid gamma\n', 1),
            ('USER.md', 'Copper Orchid second preference\n', 1),
            ('MEMORY.md', 'Copper Orchid duplicated\n\nCopper Orchid duplicated\n', 2),
            ('MEMORY.md', 'Copper Orchid gamma\n', 3),
        ]
        for name, text, revision in snapshots:
            raw = text.encode()
            sqlite.doc_sync(name, base64.b64encode(raw).decode(),
                            hashlib.sha256(raw).hexdigest(), revision)
            self.sync(name, text, revision)
            sqlite_rows = sorted((row['content'], 'document:' + row['source'], row['category'])
                                 for row in sqlite.list_facts())
            self.assertEqual(self.recall(), sqlite_rows)
        # SQLite doc_sync rejects blank base64, so native withdrawal-by-empty is
        # its own contract rather than a literal SQLite replay.
        with self.assertRaisesRegex(ValueError, 'cannot be empty or blank'):
            sqlite.doc_sync('MEMORY.md', '', hashlib.sha256(b'').hexdigest(), 4)
        self.sync('MEMORY.md', '', 4)
        self.assertEqual([row for row in self.recall()
                          if row[1] == 'document:MEMORY.md'], [])




if __name__ == '__main__':
    unittest.main()
