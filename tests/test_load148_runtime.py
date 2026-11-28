"""Issue 148: relation-query neighbor packets must not do per-pair bridge work.

Output equivalence against the pre-fix Store on the synthetic
mixed-load corpus plus explicit bridging facts, and a request-local bound on
entity-name term lookups that scales with rows, not row pairs. Synthetic
stores only; no providers, production data or environment changes.
"""
from collections import Counter
import subprocess
import sys
import types
import unittest
from unittest.mock import patch

from evaluation.load import MIXED_QUERIES, _mixed_content
from evaluation.offline import ACTOR, OTHER, fixture_service, isolated_environment, remember
from palimpsest import retrieval

BASE = '42bd537b9e0c8b6a5a15192f767c129655fa8a59'
# The pre-fix baseline lives in upstream ancestry absent from a public
# source-only snapshot. Skip only the baseline-equivalence assertion; the
# request-local scaling bound below is independent of it.
BASELINE_UNAVAILABLE = (
    'pre-fix baseline %s is not present in this source-only snapshot' % BASE
)
BRIDGING = ('Cedar gateway owner is Mira for shard 0. Synthetic runbook notes: rotation',
            'Mira is a member of team Aspen; Mira reports to Rowan',
            'Rowan manager of team Aspen owns the Maple archive',
            'Aspen router owner is Rowan for shard 1. Synthetic runbook notes: archive')
RELATION_QUERIES = (*MIXED_QUERIES, 'Who owns Cedar gateway and which team is that owner in?',
                    'Which team is Mira in and who is that manager?',
                    'Cedar gateway owner team', 'Rowan manager team Maple archive owner',
                    'Cedar gateway encryption key', 'Cedar gateway not owner')


def baseline_search():
    try:
        source = subprocess.check_output(
            ['git', 'show', BASE + ':palimpsest/store.py'], text=True,
            stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        return None
    name = 'palimpsest._load148_baseline'
    module = types.ModuleType(name)
    module.__package__ = 'palimpsest'
    sys.modules[name] = module
    exec(compile(source, 'baseline_store_pre_fix.py', 'exec'), module.__dict__)
    return module.Store._search


class RelationPacketEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        search = baseline_search()
        cls.baseline = staticmethod(search) if search is not None else None

    def setUp(self):
        env = isolated_environment()
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        fixture = fixture_service()
        self.service = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.store = self.service.store
        self.rows = [remember(self.service, content, visibility='workspace') for content in BRIDGING]
        self.rows += [remember(self.service, _mixed_content(i, 2048), visibility='workspace')
                      for i in range(60)]

    def assert_legacy_packet_equal(self, actual, expected):
        selections = [row['subject_disambiguation'] for row in actual
                      if 'subject_disambiguation' in row]
        if selections:
            self.assertTrue(all(selection == selections[0] for selection in selections))
            selection = selections[0]
            self.assertEqual(selection.get('version'), 'subject-selection-v1')
            self.assertIsInstance(selection.get('candidate_ids'), list)
            self.assertTrue(all(isinstance(value, str) and value for value in selection['candidate_ids']))
            self.assertIsInstance(selection.get('candidates_truncated'), bool)
            self.assertIsNone(selection.get('selected_id'))
            self.assertIsInstance(selection.get('selection_required'), bool)
        comparable = [{key: value for key, value in row.items()
                       if key != 'subject_disambiguation'} for row in actual]
        self.assertEqual(comparable, expected)

    def compare(self, query, **kwargs):
        kwargs = {'limit': 50, 'resolve': False, 'principal': ACTOR, **kwargs}
        expected = self.baseline(self.store, query, **kwargs)
        actual = self.store._search(query, **kwargs)
        # Subject selection is a later additive receipt; preserve the original
        # packet equality checks for every field that existed at the baseline.
        self.assert_legacy_packet_equal(actual, expected)
        return actual

    def test_outputs_match_baseline_including_admitted_neighbors(self):
        if self.baseline is None:
            self.skipTest(BASELINE_UNAVAILABLE)
        neighbor_paths = 0
        for query in RELATION_QUERIES:
            with self.subTest(query=query):
                rows = self.compare(query)
                neighbor_paths += sum(r.get('retrieval_path') == 'entity-neighbor' for r in rows)
                if query in MIXED_QUERIES[:3]:
                    self.assertTrue(rows)
                elif query in (MIXED_QUERIES[-1], 'Cedar gateway encryption key', 'Cedar gateway not owner'):
                    self.assertEqual(rows, [])
        # The packet path must actually be exercised, not vacuously equal.
        self.assertGreater(neighbor_paths, 0)
        for query in ('Who owns Cedar gateway and which team is that owner in?', MIXED_QUERIES[0]):
            self.compare(query, limit=5)
            self.compare(query, resolve=True)
            self.assert_legacy_packet_equal(
                self.store.search(query, limit=50, principal=OTHER),
                self.baseline(self.store, query, limit=50, principal=OTHER))

    def test_entity_term_lookups_scale_with_rows_not_pairs(self):
        calls = Counter()
        original = retrieval.RequestQuerySupport.terms

        def counted(self_, text):
            calls['entity' if len(text) <= 64 else 'evidence'] += 1
            return original(self_, text)
        with patch.object(retrieval.RequestQuerySupport, 'terms', counted):
            rows = self.store.search(MIXED_QUERIES[0], limit=50, resolve=False, principal=ACTOR)
        self.assertTrue(rows)
        # 64 rows; the pre-fix loop did >= 2 entity lookups for every candidate
        # pair (thousands). Allow per-seed bridge work plus query/clause terms.
        self.assertLessEqual(calls['entity'], 8 * len(self.rows) + 32, dict(calls))


if __name__ == '__main__':
    unittest.main()
