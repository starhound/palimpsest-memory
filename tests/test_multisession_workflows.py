import tempfile,unittest
from pathlib import Path
from evaluation.multisession_workflows import prepare,ingest,show,submit,verify,CASES

class MultiSessionTests(unittest.TestCase):
    def test_unapproved_capture_is_refused_and_plan_is_frozen(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'study';prepare(root)
            with self.assertRaises(ValueError):ingest(root,'constraint',{'summary':'x','facts':['invented']})
            with self.assertRaises(FileExistsError):prepare(root)

    def test_all_arms_support_correct_actual_artifact_and_control(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'study';prepare(root)
            for case in CASES:
                ingest(root,case['id'],{'summary':case['transcript'],'facts':case['facts']})
                for arm in ['ordinary_tools','good_summary','core_memory']:
                    evidence=show(root,case['id'],arm)
                    self.assertIn('context',evidence)
                    submit(root,case['id'],arm,case['expected'])
                    self.assertTrue(verify(root,case['id'],arm)['correct'])

    def test_different_artifact_is_failure_not_relabelled(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'study';prepare(root)
            submit(root,'constraint','ordinary_tools',{'release_window':'Friday 18:00 UTC'})
            self.assertFalse(verify(root,'constraint','ordinary_tools')['correct'])
