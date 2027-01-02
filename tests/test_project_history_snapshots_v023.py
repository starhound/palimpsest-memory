"""A correction changes the predecessor's citation even when its body is unchanged."""
import unittest

from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_revision import select_retained_revision

from evaluation import project_history_v023 as history
from palimpsest.cognition import _digest
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


class RetainedSnapshots(unittest.TestCase):
    def setUp(self):
        self.store = OpenSearchAuthority(OpenSearchFixture(), Embeddings(), 'demo', 'desk')
        self.store.initialize()
        self.scope = ('demo', 'desk', 'synthetic-authority')
        self.ids = {}
        for row in history._load_fixture()['history']:
            key = row['source_id']
            body = f"{row['project']} {row['date']}: {row['claim']}"
            when = row['date'] + 'T00:00:00Z'
            if key in self.ids:
                ident = self.ids[key]
                self.before = _digest(self.scope, select_retained_revision(self.store, ident, 1))
                self.store.correct(ident, body, 'user', 1, t_valid=when)
            else:
                self.ids[key] = self.store.remember(body, 'user', t_valid=when)['id']

    def snapshots(self):
        return history.retained_snapshots(self.store, self.scope, self.ids)

    def test_recompute_after_correction_not_when_seeded(self):
        previous, current, *rest = self.snapshots()
        self.assertEqual(len(rest), 4)
        self.assertEqual(previous['id'], current['id'])
        self.assertNotEqual(previous['authority_revision'], self.before)
        for number, row in enumerate((previous, current), 1):
            selected = select_retained_revision(self.store, row['id'], number)
            self.assertEqual(selected['status'], 'superseded' if number == 1 else 'active')
            self.assertEqual(row['authority_revision'], _digest(self.scope, selected))

    def test_date_in_the_text_cannot_override_an_incorrect_effective_date(self):
        row = history._load_fixture()['history'][-1]
        body = f"{row['project']} {row['date']}: {row['claim']}"
        self.ids[row['source_id']] = self.store.remember(body, 'user', t_valid='2025-01-01T00:00:00Z')['id']
        with self.assertRaises(ValueError):
            self.snapshots()

    def test_malformed_binding_is_rejected_before_readback(self):
        for scope, ids in ((None, self.ids), (42, self.ids), ((*self.scope[:2], []), self.ids),
                           (self.scope, None), (self.scope, []),
                           *((self.scope, {**self.ids, 'ns-001': value})
                             for value in ([], {}, 123, None, '  '))):
            with self.subTest(scope=scope, ids=ids), self.assertRaisesRegex(ValueError, 'invalid synthetic'):
                history.retained_snapshots(self.store, scope, ids)

    def test_wrong_scope_or_source_cannot_supply_a_snapshot(self):
        with self.assertRaises(ValueError):
            history.retained_snapshots(self.store, ('demo', 'unrelated', 'synthetic-authority'), self.ids)
        self.ids['ns-001'] = self.ids['look-001']
        with self.assertRaises(ValueError):
            self.snapshots()

    def test_forgotten_source_cannot_be_rebuilt_from_fixture_text(self):
        self.store.forget(self.ids['ns-002'], 1)
        with self.assertRaises(ValueError):
            self.snapshots()
