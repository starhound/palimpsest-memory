"""Repository revision drift must never publish a mixed native index."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from palimpsest.store import Store


class IngestionSnapshotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.commit('def original():\n    return 1\n')
        self.store = Store(Path(self.tmp.name) / 'memory.sqlite3')
        self.index = CodeIndex(self.store)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args],
                                       stderr=subprocess.DEVNULL, text=True).strip()

    def commit(self, text):
        (self.repo / 'app.py').write_text(text)
        self.git('add', 'app.py')
        self.git('-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
                 'commit', '-qm', 'snapshot')

    def snapshot(self):
        with self.store.read_connection() as db:
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'code_%' ORDER BY name")]
            return {t: [tuple(r) for r in db.execute('SELECT * FROM "' + t + '" ORDER BY rowid')]
                    for t in tables}

    def test_revision_drift_rolls_back_incremental_service_index(self):
        self.index.index_repository(str(self.repo))
        before = self.snapshot()
        self.commit('def candidate():\n    return 2\n')
        extract = CodeIndex._extract_python

        def advance_revision(index, text, path):
            rows = extract(index, text, path)
            self.commit('def intervening():\n    return 3\n')
            return rows

        with patch.object(CodeIndex, '_extract_python', advance_revision):
            with self.assertRaisesRegex(ValueError, 'repository revision changed during indexing'):
                Service(self.store).dispatch('code_index_repository', {'path': str(self.repo)})
        self.assertEqual(self.snapshot(), before, 'failed refresh changed the previous index')
        self.assertTrue(self.index.symbol('original'))
        self.assertEqual(self.index.symbol('candidate'), [])
        result = self.index.index_repository(str(self.repo))
        self.assertEqual(result['revision'], self.git('rev-parse', 'HEAD'))
        self.assertTrue(self.index.symbol('intervening'))

    def test_first_index_drift_after_postings_leaves_no_partial_registration(self):
        from palimpsest import coding_search
        refresh = coding_search.refresh_documents
        before = self.snapshot()

        def advance_after_postings(index, db, rid, **kwargs):
            refresh(index, db, rid, **kwargs)
            self.commit('def newer():\n    return 4\n')

        with patch.object(coding_search, 'refresh_documents', advance_after_postings):
            with self.assertRaisesRegex(ValueError, 'repository revision changed during indexing'):
                self.index.index_repository(str(self.repo))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.index.symbol('original'), [])

    def test_same_head_branch_drift_refuses_publication(self):
        original_head = self.git('rev-parse', 'HEAD')
        before = self.snapshot()
        extract = self.index._extract_python

        def switch_branch(text, path):
            rows = extract(text, path)
            self.git('checkout', '-q', '-b', 'intervening-branch')
            return rows

        with patch.object(self.index, '_extract_python', switch_branch):
            with self.assertRaisesRegex(ValueError, 'repository revision changed during indexing'):
                self.index.index_repository(str(self.repo))
        self.assertEqual(self.git('rev-parse', 'HEAD'), original_head)
        self.assertEqual(self.snapshot(), before)

    def test_unchanged_revision_keeps_incremental_skip_contract(self):
        first = self.index.index_repository(str(self.repo))
        second = self.index.index_repository(str(self.repo))
        self.assertEqual(first['files_indexed'], 1)
        self.assertEqual(second['files_indexed'], 0)
        self.assertEqual(second['files_skipped'], 1)
        self.assertEqual(second['revision'], first['revision'])
