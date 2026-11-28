import unittest
import copy
from unittest.mock import patch
from scripts.render_feature_acceptance import render
from scripts.validate_feature_acceptance import run
from scripts.validate_feature_acceptance import MATRIX,inventory

class FeatureAcceptanceTests(unittest.TestCase):
    def test_all_advertised_families_have_unique_executable_tests(self):
        rows=inventory()
        self.assertEqual({r['family'] for r in rows},set(MATRIX))
        self.assertGreaterEqual(len(rows),16)
        ids=[i for r in rows for i in r['test_ids']]
        self.assertEqual(len(ids),len(set(ids)))
        for row in rows:self.assertGreater(len(row['test_ids']),0)

    def test_live_vendors_are_not_implied_by_fixture_family(self):
        self.assertIn('derived-backend-fixtures',MATRIX)
        self.assertNotIn('live-vendors',MATRIX)

    def receipt(self):
        return {
            'version': 'feature-acceptance-v2', 'commit': 'a' * 40,
            'tree': 'b' * 40, 'runner_sha256': 'c' * 64,
            'project_version': '0.13.8', 'tracked_source_clean': True,
            'families_expected': ['example'], 'passed': True,
            'families': [{'family': 'example', 'test_ids': ['tests.fixture.one'],
                'tests_run': 1, 'skipped': 0, 'exit_code': 0, 'passed': True,
                'resource_warning': True, 'log_sha256': 'd' * 64}],
        }

    def test_generated_page_keeps_warnings_and_activation_boundaries(self):
        page = render(self.receipt())
        self.assertIn('Resource warnings: example', page)
        self.assertIn('not the deployed version', page)
        self.assertIn('do not establish live vendor acceptance', page)
        self.assertIn('1 distinct tests selected', page)

    def test_source_binding_and_inconsistent_pass_claims_are_rejected(self):
        baseline = self.receipt()
        for field, value in [('commit', ''), ('tree', 'bad'),
                             ('tracked_source_clean', False),
                             ('runner_sha256', 'unknown'), ('passed', False)]:
            report = copy.deepcopy(baseline)
            report[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                render(report)
        for field, value in [('skipped', 1), ('tests_run', 0), ('exit_code', 124),
                             ('test_ids', []), ('log_sha256', '')]:
            report = copy.deepcopy(baseline)
            report['families'][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                render(report)

    def test_missing_or_repeated_families_cannot_look_green(self):
        for change in ('missing', 'duplicate', 'repeated-test'):
            report = self.receipt()
            if change == 'missing':
                report['families'] = []
            elif change == 'duplicate':
                report['families'] *= 2
            else:
                report['families_expected'].append('another')
                other = copy.deepcopy(report['families'][0])
                other['family'] = 'another'
                report['families'].append(other)
            with self.subTest(change=change), self.assertRaises(ValueError):
                render(report)

    def test_failed_or_partial_execution_is_rendered_as_incomplete(self):
        report = self.receipt()
        report['families_expected'].append('not-yet-run')
        report['passed'] = False
        page = render(report)
        self.assertIn('| not-yet-run | — | — | not run |', page)
        self.assertIn('incomplete or failed', page)

    def test_uncommitted_sources_are_refused_before_any_test_execution(self):
        with patch('scripts.validate_feature_acceptance.subprocess.check_output',
                   return_value=' M palimpsest/store.py\n'), \
             patch('scripts.validate_feature_acceptance.subprocess.run') as execute:
            with self.assertRaisesRegex(ValueError, 'Commit tracked changes'):
                run('/not-created')
            execute.assert_not_called()
