import unittest
from unittest.mock import Mock
from palimpsest.maintenance import review_native


class NativeReview(unittest.TestCase):
    def setUp(self):
        self.client = Mock(namespace='n', workspace='w')
        self.row = dict(namespace='n', workspace='w', id='a'*32, content='private fixture',
                        status='active', source='fixture', category='general', revision=1,
                        updated_at='2023-01-01T10:00:00Z')
        self.client.call.return_value = dict(results=[self.row, dict(self.row, id='b'*32)], next_offset=None)

    def test_bounded(self):
        self.assertTrue(review_native(self.client, 1)['truncated'])
        report = review_native(self.client, 2)
        self.assertEqual({p['kind'] for p in report['proposals']}, {'duplicate', 'stale_decay'})
        self.assertNotIn('private fixture', str(report))
        self.assertTrue(all(c.args[0]=='memory_browse' for c in self.client.call.call_args_list))

    def test_scope(self):
        self.row['namespace'] = 'foreign'
        with self.assertRaises(ValueError):
            review_native(self.client)

    def test_cursor(self):
        self.client.call.return_value['next_offset'] = 0
        with self.assertRaises(ValueError):
            review_native(self.client)
