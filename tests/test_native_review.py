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
        page = self.client.call.return_value
        self.client.call.return_value = dict(results=[self.row], next_offset=1)
        self.assertTrue(review_native(self.client, 1)['truncated'])
        self.client.call.return_value = page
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

    def test_tied_browse_order_does_not_change_review_or_dismissal_keys(self):
        rows = [dict(self.row, id=letter * 32, content=claim) for letter, claim in (
            ('a', 'Theme is blue'), ('b', 'Theme is blue'), ('c', 'Theme is green'))]
        self.client.call.return_value = dict(results=rows, next_offset=None)
        first = review_native(self.client)
        self.assertEqual({p['kind'] for p in first['proposals'] if len(p['ids']) > 1},
                         {'duplicate', 'contradiction'})
        rows.reverse()
        second = review_native(self.client)
        self.assertEqual(first['evidence'], second['evidence'])
        self.assertEqual(first['proposals'], second['proposals'])

    def test_last_page_respects_the_remaining_read_limit(self):
        rows = [dict(self.row, id=f'{i:032x}') for i in range(27)]

        def browse(tool, args):
            self.assertEqual(tool, 'memory_browse')
            offset = args['offset']
            end = offset + args['limit']
            return dict(results=rows[offset:end], next_offset=end if end < len(rows) else None)

        self.client.call.side_effect = browse
        report = review_native(self.client, 26)
        self.assertTrue(report['truncated'])
        self.assertEqual(len(report['evidence']), 26)
        self.assertEqual([call.args[1] for call in self.client.call.call_args_list],
                         [{'offset': 0, 'limit': 25}, {'offset': 25, 'limit': 1}])

    def test_oversize_final_page_is_rejected(self):
        with self.assertRaises(ValueError):
            review_native(self.client, 1)

    def test_scope(self):
        self.row['namespace'] = 'foreign'
        with self.assertRaises(ValueError):
            review_native(self.client)

    def test_cursor(self):
        self.client.call.return_value['next_offset'] = 0
        with self.assertRaises(ValueError):
            review_native(self.client)
