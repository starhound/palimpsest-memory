"""Default-off SQLite-global document recall with exact replacement/withdrawal."""
import base64
import hashlib
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_memory_documents import OpenSearchMemoryDocuments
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
        raw = text.encode()
        return self.docs.sync(name, base64.b64encode(raw).decode(),
                              hashlib.sha256(raw).hexdigest(), revision, principal=OWNER)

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
        remember = self.authority.remember
        calls = {'n': 0}

        def fail_second(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 2:
                raise RuntimeError('synthetic recall reconciliation failure')
            return remember(*args, **kwargs)

        with patch.object(self.authority, 'remember', side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, 'synthetic recall reconciliation'):
                self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.docs.document('MEMORY.md', principal=OWNER)['revision'], 1)
        self.sync('MEMORY.md', 'Copper Orchid new one\n\nCopper Orchid new two\n', 1)
        self.assertEqual(self.recall(), [
            ('Copper Orchid new one', 'document:MEMORY.md', 'general'),
            ('Copper Orchid new two', 'document:MEMORY.md', 'general'),
        ])


if __name__ == '__main__':
    unittest.main()
