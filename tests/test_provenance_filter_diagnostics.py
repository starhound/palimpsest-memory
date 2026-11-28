"""Actual provenance rejection counts, never stored evidence or content."""
import json
from pathlib import Path
import tempfile
import unittest

from palimpsest.filter_diagnostics import DiagnosticError, QueryFilterCounts
from palimpsest.security import Principal
from palimpsest.store import Store


class ProvenanceFilterDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'synthetic.db', namespace='provenance-counts', workspace='w')
        self.admin = Principal('synthetic', 'owner', 'deploy', 'w', 'admin', 'credential')
        self.rows = []

    def fact(self, **values):
        row = self.store.remember('nebula MARKER_CONTENT', 'MARKER_SOURCE',
                                  owner_agent='owner', owner_deployment='deploy')
        self.store.provenance_repair(row['id'], source_ref='MARKER_EVIDENCE')
        if values:
            with self.store._connection(write=True) as db:
                db.execute('UPDATE memories SET ' + ','.join(key + '=?' for key in values) + ' WHERE id=?',
                           (*values.values(), row['id']))
        self.rows.append(row)
        return row

    def reports(self):
        return [self.store.retrieval_diagnostics(principal=self.admin, **args) for args in
                ({}, {'query': 'nebula', 'limit': 20})]

    def assert_private(self, reports):
        serialized = json.dumps(reports)
        self.assertNotIn('MARKER', serialized)
        for row in self.rows:
            self.assertNotIn(row['id'], serialized)

    def test_actual_state_reasons_match_inventory_query_and_search(self):
        good = self.fact()
        self.fact(provenance_status='legacy')
        self.fact(provenance_status='legacy', provenance_complete=0)
        self.fact(provenance_status='unverifiable')
        self.fact(provenance_status='MARKER_UNKNOWN_PROVENANCE')
        self.fact(provenance_status='superseded')
        self.fact(stale_status='MARKER_UNKNOWN_STALE')
        reports = self.reports()
        expected = {'provenance_legacy': 1, 'provenance_incomplete': 1,
                    'provenance_unverifiable': 2, 'provenance_superseded': 1,
                    'stale_unverifiable': 1}
        for report in reports:
            stage = report['stages']['support']
            self.assertEqual((stage['input'], stage['rejected'], stage['passed']), (7, 6, 1))
            self.assertEqual({code: count for code, count in stage['reasons'].items() if count}, expected)
        self.assertEqual([r['id'] for r in self.store.search('nebula', principal=self.admin)], [good['id']])
        self.assert_private(reports)

    def test_overlapping_reasons_remain_truthful_not_a_partition(self):
        self.fact(provenance_status='unverifiable', provenance_complete=0,
                  stale_status='unverifiable', support_score=.1)
        reports = self.reports()
        for report in reports:
            stage = report['stages']['support']
            self.assertEqual(stage['rejected'], 1)
            self.assertEqual({code: n for code, n in stage['reasons'].items() if n}, {
                'provenance_unverifiable': 1, 'provenance_incomplete': 1,
                'stale_unverifiable': 1, 'support_below_threshold': 1})
        self.assert_private(reports)

    def test_legacy_requires_explicit_repair_not_stale_revalidation(self):
        row = self.fact(provenance_status='legacy', provenance_hash='synthetic-fixture-hash')
        self.assertEqual(self.store.stale_revalidate(row['id'], source_hash='synthetic-fixture-hash')['outcome'],
                         'revalidated')
        self.store.provenance_repair(row['id'])
        self.assertEqual(self.store.provenance_inspect(row['id'])['classification'], 'repairable')
        self.assertEqual(self.store.search('nebula'), [])
        repaired = self.store.provenance_repair(row['id'], user_confirmed=True)
        self.assertTrue(repaired['repair_applied'])
        self.assertEqual([r['id'] for r in self.store.search('nebula')], [row['id']])
        for report in self.reports():
            self.assertEqual(report['stages']['support']['rejected'], 0)

    def test_reason_protocol_still_refuses_arbitrary_stored_labels(self):
        observer = QueryFilterCounts()
        observer.begin(1, truncated=False)
        from palimpsest.filter_diagnostics import QUERY_STAGES
        for name, _ in QUERY_STAGES:
            if name == 'support':
                with self.assertRaises(DiagnosticError):
                    observer.stage(name, 1, {'MARKER_UNKNOWN_PROVENANCE': 1})
                break
            observer.stage(name, 0, {})
        with self.assertRaises(DiagnosticError):
            observer.result()
