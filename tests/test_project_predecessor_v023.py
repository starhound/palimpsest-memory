"""Read a single adjacent, retained predecessor without changing ordinary selection."""
import unittest
from unittest.mock import patch

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_revision import inspect_retained, select_retained_revision

from palimpsest.cognition import Authority, _Unavailable
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class ProjectPredecessor(unittest.TestCase):
    def setUp(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'demo', 'desk')
        self.store.initialize()
        self.label = 'Amber Library'
        self.before = 'Amber Library chose local storage.'
        self.after = 'Amber Library added an optional mirror.'
        self.ident = self.store.remember(self.before, 'user', t_valid='2025-01-01T00:00:00Z')['id']
        self.store.correct(self.ident, self.after, 'user', 1, t_valid='2025-06-01T00:00:00Z')
        self.reader = Authority('http://127.0.0.1:15301/mcp', 'demo', 'desk', 'r' * 32, exact_bridge=True)
        client = self.reader._client
        self.enterContext(patch.object(client, 'cognition_identity', return_value='synthetic'))
        self.enterContext(patch.object(client, 'inspect', side_effect=lambda i: inspect_retained(self.store, i)))
        self.select = self.enterContext(patch.object(client, 'select_retained_revision', side_effect=self.metadata))
        self.tip, = self.reader.snapshot([self.ident])[1]

    def metadata(self, ident, *, revision):
        return select_retained_revision(self.store, ident, revision)

    def lookup(self):
        return self.reader.project_predecessor(self.tip, self.label)

    def test_only_adjacent_closed_predecessor_and_ordinary_selection_stays_current(self):
        prior = self.lookup()
        self.assertEqual(prior['content'], self.before)
        self.assertEqual(prior['id'], self.ident)
        self.assertNotEqual(prior['revision'], self.tip['revision'])
        self.assertEqual(prior['status'], 'superseded')
        self.assertEqual(prior['t_invalid'], '2025-06-01T00:00:00Z')
        self.assertEqual(self.reader.snapshot([self.ident])[1], [self.tip])

    def test_other_project_and_partial_label_are_not_history(self):
        for label in ('LibraryX', 'Amber Lib', 'Unrelated', ''):
            with self.subTest(label=label):
                self.assertIsNone(self.reader.project_predecessor(self.tip, label))

    def test_a_changed_tip_or_wrong_digest_cannot_release_a_predecessor(self):
        self.tip['revision'] = '0' * 64
        with self.assertRaises(_Unavailable):
            self.lookup()

    def test_malformed_suppressed_or_non_adjacent_metadata_is_withheld(self):
        for change in ({'revision': True}, {'status': 'redacted'}, {'source': 'canary'},
                       {'content_sha256': '0' * 64}, {'t_invalid': None},
                       {'t_valid': '2025-06-01T00:00:00Z'}, {'t_invalid': '2025-02-01T00:00:00Z'}):
            def altered(ident, *, revision, extra=change):
                record = self.metadata(ident, revision=revision)
                return dict(record, **extra) if revision == 1 else record
            self.select.side_effect = altered
            with self.subTest(change=change), self.assertRaises(_Unavailable):
                self.lookup()

    def test_correction_before_second_history_read_invalidates_adjacency(self):
        reads = []

        def race(ident, *, revision):
            if revision == 1:
                reads.append(ident)
                if len(reads) == 2:
                    self.store.correct(ident, 'Amber Library now archived.', 'user', 2,
                                       t_valid='2025-07-01T00:00:00Z')
            return self.metadata(ident, revision=revision)

        self.select.side_effect = race
        with self.assertRaises(_Unavailable):
            self.lookup()
        self.assertEqual(reads, [self.ident, self.ident])
        self.tip, = self.reader.snapshot([self.ident])[1]
        self.assertEqual(self.lookup()['content'], self.after)

    def test_correction_while_reading_predecessor_invalidates_delivery(self):
        def race(ident, *, revision):
            record = self.metadata(ident, revision=revision)
            if revision == 1:
                self.store.correct(ident, 'Amber Library now archived.', 'user', 2,
                                   t_valid='2025-07-01T00:00:00Z')
            return record
        self.select.side_effect = race
        with self.assertRaises(_Unavailable):
            self.lookup()
