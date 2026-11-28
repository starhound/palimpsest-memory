"""Offline release gate controls, not a change to core retrieval policy."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from palimpsest.evaluation import load_manifest, run_evaluation
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class EvaluationTemporalContractTests(unittest.TestCase):
    def test_distinct_active_records_are_not_a_correction(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'distinct.db', namespace='eval', workspace='a')
            old = remember_verified(store, 'Casey backup uses local SQLite storage', 'corpus', t_valid='2026-01-01')
            new = remember_verified(store, 'Casey backup uses local SQLite storage after migration', 'corpus', t_valid='2026-02-01')
            hits = store.search('local SQLite storage')
            self.assertEqual({row['id'] for row in hits}, {old['id'], new['id']})
            self.assertTrue(all(row['status'] == 'active' for row in hits))
            self.assertEqual(store.correction_history(old['id'])['events'], [])
            # No assertion that a distinct, later fact must outrank a relevant one.

    def test_report_compatibility_and_deterministic_controls(self):
        report = run_evaluation(commit='fixed')
        self.assertEqual(report, run_evaluation(commit='fixed'))
        self.assertEqual(set(report), {'runner_version', 'commit', 'dataset_version', 'dataset_hash',
                                      'thresholds', 'checks', 'failures', 'passed'})
        self.assertEqual([row['name'] for row in report['checks']], load_manifest()['cases'])
        self.assertEqual(report['thresholds'], {'minimum_passed': 8})
        self.assertEqual(report['failures'], [])
        self.assertTrue(report['passed'])
        detail = next(row['detail'] for row in report['checks'] if row['name'] == 'freshness_bitemporal')
        self.assertEqual(detail.count('=pass'), 6)
        self.assertNotIn('=FAIL', detail)

    def test_freshness_gate_rejects_each_temporal_and_lineage_regression(self):
        # Mutate only evaluation's Store dependency, exercising real stores first.
        # Every broken positive/negative control must fail the aggregate report.
        for fault, expected in (
            ('stale_current', 'current_read_returns_correction'),
            ('leak_superseded', 'superseded_original_hidden_from_current_read'),
            ('empty_history', 'asof_before_boundary_reads_original'),
            ('retroactive', 'correction_not_retroactive'),
            ('missing_interval_version', 'interval_window_exposes_both_versions'),
            ('inclusive_end', 'interval_window_exposes_both_versions'),
            ('wrong_lineage', 'correction_lineage_binds_old_and_new_content'),
        ):
            class FaultyStore(Store):
                def search(self, query, **kwargs):
                    rows = super().search(query, **kwargs)
                    if query != 'local SQLite storage':
                        return rows
                    old = lambda: super(FaultyStore, self).search(query, as_of='2026-01-15T00:00:00Z')
                    new = lambda: super(FaultyStore, self).search(query, as_of='2026-02-01T00:00:00Z')
                    if not kwargs:
                        if fault == 'stale_current':
                            return old()
                        if fault == 'leak_superseded':
                            return rows + old()
                    if kwargs.get('as_of') == '2026-01-15T00:00:00Z':
                        if fault == 'empty_history':
                            return []
                        if fault == 'retroactive':
                            return new()
                    if fault == 'missing_interval_version' and 'overlap_start' in kwargs and 'overlap_end' in kwargs:
                        return rows[:1]
                    if fault == 'inclusive_end' and kwargs.get('overlap_end') == '2026-02-01T00:00:00Z':
                        return rows + new()
                    return rows

                def correction_history(self, *args, **kwargs):
                    report = super().correction_history(*args, **kwargs)
                    if fault == 'wrong_lineage':
                        report = copy.deepcopy(report)
                        report['events'][0]['new_fact_id'] = report['events'][0]['old_fact_id']
                    return report

            with self.subTest(fault=fault), patch('palimpsest.evaluation.Store', FaultyStore):
                report = run_evaluation(commit='fixed')
                self.assertFalse(report['passed'])
                self.assertEqual(report['failures'], ['freshness_bitemporal'])
                freshness = next(row for row in report['checks'] if row['name'] == 'freshness_bitemporal')
                self.assertIn(expected + '=FAIL', freshness['detail'])


if __name__ == '__main__':
    unittest.main()
