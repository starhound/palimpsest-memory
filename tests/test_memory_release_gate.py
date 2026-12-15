import unittest

from evaluation.memory_release_gate import release_report, MINIMUM


class ReleaseGateTests(unittest.TestCase):
    def fixture(self):
        return {k:[42 if k.endswith('_ms') else True]*n for k,n in MINIMUM.items()}

    def test_cannot_pass_without_restore_or_paraphrases(self):
        for k in MINIMUM:
            cases = self.fixture()
            cases[k].pop()
            self.assertFalse(release_report(cases)['ready'])

    def test_accepts_at_target_not_above(self):
        cases = self.fixture()
        cases['paraphrase'][-1] = False
        self.assertTrue(release_report(cases)['ready'])
        cases['current'][-1] = False
        self.assertFalse(release_report(cases)['ready'])

    def test_privacy_or_restore_failure_blocks_release(self):
        for key in ('isolation', 'restart', 'restore'):
            cases = self.fixture()
            cases[key][-1] = False
            self.assertIn(key, release_report(cases)['blocked'])
