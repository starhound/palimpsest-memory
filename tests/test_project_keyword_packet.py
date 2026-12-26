import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ProjectPacketTests(unittest.TestCase):
    query = 'Topaz Raven SDK C# RenderCore WidgetTests'

    def setUp(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'vm', 'default')
        self.store.initialize()
        self.a = self.store.remember('Topaz uses Raven SDK with C# and RenderCore.', 'user')['id']
        self.b = self.store.remember('Topaz runs WidgetTests nightly.', 'user')['id']

    def test_pair_and_order_independent_facets(self):
        for query in (self.query, 'Topaz WidgetTests RenderCore', 'Topaz RenderCore WidgetTests'):
            rows = self.store.search(query, 2)
            self.assertEqual({row['id'] for row in rows}, {self.a, self.b})
            self.assertTrue(all('bsc_similarity' in row for row in rows))
        self.assertEqual(self.store.search(self.query, 1), [])
        self.assertEqual(self.store.search(self.query, prefetch=True), [])

    def test_no_cross_project_missing_predicate_or_language_match(self):
        self.store.remember('Jasper runs LedgerTests.', 'user')
        for query in ('Topaz RenderCore LedgerTests', self.query + ' PhantomTests',
                      self.query.replace('C#', 'C++'), 'Does Topaz require RenderCore in WidgetTests?',
                      'Topaz owns RenderCore WidgetTests', 'Topaz RenderCore AND WidgetTests'):
            self.assertEqual(self.store.search(query), [], query)

    def test_stale_packet_is_not_partially_returned(self):
        original = self.store._recall_docs
        reads = []
        def read(ids):
            docs = original(ids)
            reads.append(list(ids))
            if len(reads) == 3:
                for doc in docs:
                    if doc['_id'] == self.b:
                        doc['_seq_no'] += 1
            return docs
        with patch.object(self.store, '_recall_docs', side_effect=read):
            self.assertEqual(self.store.search(self.query), [])
        self.assertEqual(len(reads), 3)
