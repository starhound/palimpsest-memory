import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ManagedBrowseTests(unittest.TestCase):
    def setUp(self):
        self.backend = OpenSearchFixture()
        self.store = OpenSearchAuthority(self.backend, Embeddings(), 'vm', 'default')
        self.store.initialize()

    def test_exact_sources_and_scope_count_without_unrelated_readback(self):
        for source in ('user', 'memory', 'memory-extra', 'other'):
            self.store.remember(source, source)
        with patch.object(self.backend, '_request', wraps=self.backend._request) as request:
            page = self.store.browse(limit=1, sources=['memory', 'user'])
        self.assertEqual((page['scope_count'], page['matched_count'], page['next_offset']), (4, 2, 1))
        self.assertEqual([row['source'] for row in page['results']], ['memory'])
        readbacks = [args[2]['ids'] for args, _ in request.call_args_list if args[1].startswith('/_mget')]
        self.assertEqual(readbacks, [[page['results'][0]['id']]])
        last = self.store.browse(limit=1, offset=1, sources=['memory', 'user'])
        self.assertEqual(last['results'][0]['source'], 'user')
        self.assertIsNone(last['next_offset'])
        self.assertEqual(self.store.browse(sources=['absent']), {
            'scope_count': 4, 'matched_count': 0, 'results': [], 'next_offset': None})
        self.assertEqual(set(self.store.browse()), {'results', 'next_offset'})
