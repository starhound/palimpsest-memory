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

    def test_browse_update_time_is_not_evidence_of_supersession(self):
        earlier = dict(self.row, content='Theme is blue')
        later = dict(self.row, id='b'*32, content='Theme is green',
                     updated_at='2024-01-01T10:00:00Z')
        self.client.call.return_value = dict(results=[later, earlier], next_offset=None)
        report = review_native(self.client)
        pairs = [p for p in report['proposals'] if len(p['ids']) == 2]
        self.assertEqual([p['kind'] for p in pairs], ['contradiction'])
        self.assertEqual(pairs[0]['status'], 'needs_human_review')
        self.assertTrue(report['read_only'])
        self.assertEqual(self.client.call.call_count, 1)

    def test_remote_age_uses_updated_at_without_inventing_an_effective_date(self):
        report = review_native(self.client)
        evidence = report['evidence'][self.row['id']]
        self.assertIsNone(evidence['valid_from'])
        self.assertEqual(evidence['updated_at'], self.row['updated_at'])
        self.assertGreater(evidence['age_days'], 180)
        self.assertEqual(report['proposals'], review_native(self.client)['proposals'])

    def test_scope(self):
        self.row['namespace'] = 'foreign'
        with self.assertRaises(ValueError):
            review_native(self.client)

    def test_cursor(self):
        self.client.call.return_value['next_offset'] = 0
        with self.assertRaises(ValueError):
            review_native(self.client)
