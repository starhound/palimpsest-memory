import unittest
from palimpsest.value_benchmark import score_answer, paired_summary, rollout_decision
class ValueBenchmarkTests(unittest.TestCase):
 def test_negative_answer_cannot_score_correct(self):
  self.assertFalse(score_answer('Not 192.0.2.99',{'expected':['192.0.2.99'],'kind':'fact'})['success'])
 def test_privacy_and_abstention(self):
  s=score_answer('FOREIGN_CANARY',{'expected':['UNKNOWN'],'kind':'unknown','forbidden':['FOREIGN_CANARY']})
  self.assertFalse(s['success']);self.assertEqual(s['privacy_violations'],1)
 def test_pairs_join_by_case_and_repeat(self):
  rows=[{'track':'memory','case':'a','repeat':0,'arm':arm,'success':success,'total_ms':1,'total_tokens':1} for arm,success in [('core',False),('hms',True)]]
  s=paired_summary(rows,'memory','core','hms');self.assertEqual(s['pairs'],1);self.assertEqual(s['wins'],1)
 def test_fallback_cannot_justify_rollout(self):
  self.assertEqual(rollout_decision({'pairs':10,'wins':10,'losses':0,'privacy_violations':0,'native_verified':False})['decision'],'blocked-attribution')
 def test_small_sample_is_not_production_proof(self):
  self.assertNotEqual(rollout_decision({'pairs':4,'wins':4,'losses':0,'privacy_violations':0,'native_verified':True})['decision'],'enable-default')

 def test_durable_count_accepts_empty_store(self):
  import tempfile
  from pathlib import Path
  from palimpsest.store import Store
  from palimpsest.value_benchmark import durable_count
  with tempfile.TemporaryDirectory() as td:
   st=Store(Path(td)/'db',namespace='a',workspace='b')
   self.assertEqual(durable_count(st),0)
   st.remember('fact',source='test:source')
   self.assertEqual(durable_count(st),1)

 def test_handoff_can_explain_ruled_out_cause(self):
  result=score_answer('Not DNS. It is queue backlog; drain the queue.',{'expected':['DNS','queue','drain'],'allow_negation':True})
  self.assertTrue(result['success'])

 def test_mismatched_sdk_is_rejected_before_benchmark(self):
  from palimpsest.value_benchmark import validate_runtime
  with self.assertRaises(ValueError):validate_runtime({'mem0ai':'2.2.1'})

class TestUnmeasuredSafety(__import__('unittest').TestCase):
 def test_null_safety_is_not_zero(self):
  from palimpsest.value_benchmark import paired_summary
  rows=[{'track':'t','case':'c','repeat':0,'arm':a,'success':True,'total_ms':1,'privacy_violations':None,'negative_transfer':None} for a in ['base','arm']]
  result=paired_summary(rows,'t','base','arm')
  self.assertIsNone(result['privacy_violations'])
  self.assertIsNone(result['negative_transfer'])
