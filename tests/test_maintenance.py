import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from palimpsest.store import Store


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'test.sqlite'
        self.store = Store(self.db, namespace='n', workspace='w')

    def plan(self, *args):
        from palimpsest.maintenance import main
        out = StringIO()
        with redirect_stdout(out):
            main(['--db', str(self.db), '--namespace', 'n', '--workspace', 'w', *args])
        return json.loads(out.getvalue())

    def test_only_current_explicit_consent_for_receipted_promotion(self):
        self.store.capture_consent_set('active', [], 'durable', 'retain', 'user', 0)
        turn = self.store.ingest_turn('conv', 'session', 't1', 'Remember that I prefer tea')
        self.assertTrue(turn['candidate_id'])
        report = self.plan()
        proposal, = report['proposals']
        self.assertEqual(proposal['kind'], 'promotion')
        self.assertEqual(proposal['ids'], [turn['candidate_id']])
        self.assertNotIn('tea', json.dumps(report))
        self.assertEqual(self.store.candidate_list()[0]['status'], 'pending')
        self.store.capture_consent_set('revoked', [], 'durable', 'retain', 'user', 1)
        self.assertNotIn(turn['candidate_id'], json.dumps(self.plan()))

    def test_visibility_and_bounds(self):
        self.store.remember('private', 'hidden', visibility='private')
        self.store.remember('future', 'hidden', t_valid='2999-01-01T00:00:00Z')
        self.assertFalse(self.plan()['evidence'])
        for text in ('one', 'two'):
            self.store.remember(text, 'source')
        result = self.plan('--limit', '1')
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['evidence']), 1)

    def test_comparisons_and_decay(self):
        old = self.store.remember('Theme is blue', 'manual', t_valid='2000-01-01T00:00:00Z')
        new = self.store.remember('Theme is green', 'manual', t_valid='2001-01-01T00:00:00Z')
        self.store.remember('Always save local reports before exiting', 'manual')
        self.store.remember('Always save local reports before exiting now', 'manual')
        report = self.plan()
        by_kind = {p['kind']: p for p in report['proposals']}
        self.assertEqual(by_kind['supersession']['ids'], [old['id'], new['id']])
        self.assertEqual(report['evidence'][old['id']]['valid_from'], old['t_valid'])
        self.assertEqual(report['evidence'][new['id']]['valid_from'], new['t_valid'])
        self.assertIn('contradiction', by_kind)
        self.assertIn('near_duplicate', by_kind)
        self.assertIn('stale_decay', by_kind)
        self.assertLess(report['evidence'][old['id']]['freshness_weight'], 0.5)

    def test_negation_is_not_a_merge_and_equal_time_is_not_precedence(self):
        for claim in ('The default color scheme is enabled', 'The default color scheme is not enabled'):
            self.store.remember(claim, 'manual', t_valid='2001-01-01T00:00:00Z')
        pairs = [p for p in self.plan()['proposals'] if len(p['ids']) == 2]
        self.assertEqual([p['kind'] for p in pairs], ['contradiction'])

    def test_local_scope_and_reversible_duplicate(self):
        a = self.store.remember('Theme is blue', 'source:a')['id']
        b = self.store.remember('Theme is blue', 'source:b')['id']
        Store(self.db, 'n', 'other').remember('Theme is blue', 'hidden')
        before = self.db.read_bytes()
        result = self.plan()
        self.assertEqual(before, self.db.read_bytes())
        self.assertNotIn('Theme', json.dumps(result))
        proposal, = result['proposals']
        self.assertEqual(proposal['kind'], 'duplicate')
        self.assertEqual(set(proposal['ids']), {a, b})
        self.assertEqual(proposal['undo']['remove'], proposal['id'])
        withdrawn = self.plan('--dismiss', proposal['id'])
        self.assertEqual(withdrawn['proposals'], [])
        self.assertEqual(withdrawn['dismissed'], [proposal['id']])
        self.assertEqual(self.plan()['proposals'], result['proposals'])

    def test_expired_or_implicit_consent_not_suggested(self):
        self.store.ingest_turn('conv', 'session', 't1', 'Remember that I prefer tea')
        fact = self.store.remember('expired', 'manual')
        with self.store.transaction() as db:
            db.execute('INSERT INTO retention VALUES(?,?,?)',
                       (fact['id'], '2001-01-01T00:00:00Z', 'test'))
        self.assertFalse(self.plan()['evidence'])
