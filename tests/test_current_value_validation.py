import unittest
from evaluation.current_value_validation import summarize,CASE_IDS,ARMS

class CurrentValueTests(unittest.TestCase):
    def test_missing_and_duplicate_trials_refused(self):
        with self.assertRaises(ValueError):summarize([])
        with self.assertRaises(ValueError):summarize([{'case':CASE_IDS[0],'arm':ARMS[0]}]*len(CASE_IDS)*len(ARMS))

    def test_failed_provider_is_not_scored_as_task_success(self):
        rows=[{'case':c,'arm':a,'completed':False,'correct':None,'milliseconds':1,'context_bytes':0} for c in CASE_IDS for a in ARMS]
        result=summarize(rows)
        self.assertEqual(result['completed'],0)
        self.assertFalse(result['all_trials_completed'])
        for arm in ARMS:self.assertIsNone(result['arms'][arm]['correct_rate'])

    def test_matched_denominators_and_ties_explicit(self):
        rows=[{'case':c,'arm':a,'completed':True,'correct':True,'milliseconds':1,'context_bytes':0} for c in CASE_IDS for a in ARMS]
        result=summarize(rows)
        self.assertEqual(result['completed'],len(CASE_IDS)*len(ARMS))
        self.assertEqual(result['core_vs_summary']['wins'],0)
        self.assertEqual(result['core_vs_summary']['losses'],0)
