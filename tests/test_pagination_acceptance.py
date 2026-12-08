"""Large-result and merged-vector-fence pagination acceptance on synthetic SQLite."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import search_pagination as paging
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class PaginationAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'memory.db', namespace='n', workspace='w')

    def fact(self, text='Cedar backup synthetic', **kwargs):
        # Explicit legacy provenance is refused until a real repair.
        return remember_verified(self.store, text, 'fixture', t_valid='2000-01-01T00:00:00Z', **kwargs)

    def page(self, **kwargs):
        return paging.search_page(self.store, 'Cedar backup', **kwargs)

    def collect(self, first, limit):
        results = list(first['results'])
        while first['next_cursor']:
            first = self.page(limit=limit, cursor=first['next_cursor'])
            results.extend(first['results'])
        return results

    def test_pages_enumerate_more_than_the_legacy_thousand_candidate_window(self):
        with self.store.transaction():
            expected = {self.fact('Cedar backup synthetic %s' % i)['id'] for i in range(1005)}
        first = self.page(limit=100)
        rows = self.collect(first, 100)
        self.assertEqual(first['snapshot_result_count'], len(expected))
        self.assertEqual(len(rows), len(expected))
        self.assertEqual({row['id'] for row in rows}, expected)
        self.assertEqual(first['candidate_window'], 'exhaustive_within_snapshot_budget')

    def test_capacity_exhaustion_refuses_instead_of_returning_an_incomplete_window(self):
        with self.store.transaction():
            for index in range(6):
                self.fact('Cedar backup synthetic %s' % index)
        with patch.object(paging, 'MAX_RESULTS', 4):
            with self.assertRaisesRegex(paging.CursorError, 'capacity'):
                self.page(limit=2)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM search_page_snapshots').fetchone()[0], 0)

    def test_new_memory_vector_revision_initialization_does_not_invalidate_snapshot(self):
        expected = {self.fact('Cedar backup original %s' % i)['id'] for i in range(5)}
        first = self.page(limit=2)
        inserted = self.fact('Cedar backup later')
        self.assertTrue(inserted['vector_revision'])
        rows = self.collect(first, 2)
        self.assertEqual({row['id'] for row in rows}, expected)
        self.assertNotIn(inserted['id'], expected)

    def test_retention_is_rechecked_at_exact_submillisecond_expiry(self):
        row = self.fact()
        self.fact('Cedar backup another')
        with self.store.transaction() as db:
            db.execute('INSERT INTO retention VALUES(?,?,?)',
                       (row['id'], '2030-01-01T00:00:00.000200Z', 'suppress'))
        with patch.object(self.store, '_now', return_value='2030-01-01T00:00:00.000100Z'):
            first = self.page(limit=1, as_of='2020-01-01T00:00:00Z')
            self.assertEqual(first['snapshot_result_count'], 2)
        with patch.object(self.store, '_now', return_value='2030-01-01T00:00:00.000200Z'):
            with self.assertRaises(paging.CursorError):
                self.page(limit=1, as_of='2020-01-01T00:00:00Z', cursor=first['next_cursor'])

    def test_replacement_cannot_rehydrate_new_content_under_old_snapshot_annotations(self):
        victim = self.fact('Cedar backup original')
        self.fact('Cedar backup another')
        first = self.page(limit=1)
        with self.store.transaction() as db:
            row = dict(db.execute('SELECT * FROM memories WHERE id=?', (victim['id'],)).fetchone())
            row['content'] = 'Cedar backup REPLACEMENT'
            columns = ','.join(row)
            marks = ','.join('?' for _ in row)
            db.execute(f'INSERT OR REPLACE INTO memories({columns}) VALUES({marks})', list(row.values()))
        with self.assertRaises(paging.CursorError):
            self.page(limit=1, cursor=first['next_cursor'])

    def test_rejected_candidates_before_supported_rows_do_not_hide_later_results(self):
        with self.store.transaction() as db:
            for index in range(1001):
                row = self.fact('Cedar backup rejected %s' % index)
                db.execute('UPDATE memories SET support_score=0 WHERE id=?', (row['id'],))
            expected = {self.fact('Cedar backup supported %s' % i)['id'] for i in range(3)}
        first = self.page(limit=2)
        self.assertEqual({row['id'] for row in self.collect(first, 2)}, expected)


    def test_python_candidate_work_budget_refuses_and_recovers_without_snapshot(self):
        from palimpsest import retrieval
        for index in range(10):
            self.fact('Cedar backup synthetic %s' % index)
        clock = [0]
        examined = []
        original = retrieval.query_support_tokens
        def tokens(text, *, ordinary=False):
            if 'synthetic' in text:
                examined.append(text)
                clock[0] = paging.MAX_REQUEST_SECONDS + 1
            return original(text, ordinary=ordinary)
        with patch.object(paging.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(retrieval, 'query_support_tokens', side_effect=tokens):
            with self.assertRaisesRegex(paging.CursorError, 'work budget'):
                self.page(limit=2)
        self.assertEqual(len(examined), 1)
        with self.store._connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM search_page_snapshots').fetchone()[0], 0)
        self.assertEqual(self.page(limit=2)['snapshot_result_count'], 10)


if __name__ == '__main__':
    unittest.main()
