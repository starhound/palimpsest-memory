"""Current recall excludes the exact canary label, not similar sources."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class CurrentCanaryEligibilityTests(unittest.TestCase):
    def assert_current_eligibility(self, remember, inspect, search):
        expected = set()
        for source, label in [('canary', 'probe'), ('canary-control', 'near match'), ('fixture', 'ordinary')]:
            content = f'Copper Orchid synthetic {label} record'
            ident = remember(content, source)['id']
            row = inspect(ident)
            self.assertEqual((row['content'], row['source']), (content, source))
            if source != 'canary':
                expected.add(ident)
        # Verify the existing prefetch contract before comparing ordinary recall.
        for prefetch in (True, False):
            with self.subTest(prefetch=prefetch):
                rows = search('Copper Orchid', limit=5, prefetch=prefetch)
                self.assertEqual({row['id'] for row in rows}, expected)

    def test_sqlite(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]) as directory:
            store = Store(Path(directory) / 'synthetic.sqlite3')

            def remember(content, source):
                # SQLite provenance repair refuses canaries. Label an otherwise
                # verified row so absence cannot be explained by provenance.
                row = remember_verified(store, content, 'fixture')
                with store._connection(write=True) as db:
                    db.execute('UPDATE memories SET source=? WHERE id=?', (source, row['id']))
                return row

            self.assert_current_eligibility(remember, store.inspect, store.search_hybrid)

    def test_opensearch(self):
        # This fixture returns unfiltered candidates, exercising fresh readback.
        store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'synthetic', 'fixture')
        store.initialize()
        self.assert_current_eligibility(store.remember, store.inspect, store.search)
