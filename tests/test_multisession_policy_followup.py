import tempfile,unittest
from pathlib import Path
from evaluation.multisession_workflows import prepare,ingest,show,CASES
class ExplicitPolicyStudyTests(unittest.TestCase):
 def test_default_failure_preserved_and_explicit_policy_only_recovers_ticket(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)/'study';prepare(root)
   for c in CASES:ingest(root,c['id'],{'summary':c['transcript'],'facts':c['facts']})
   self.assertEqual(show(root,'resume-ticket','core_memory')['context'],[])
   enabled=show(root,'resume-ticket','core_memory',workflow_policy=True)
   self.assertEqual(len(enabled['context']),1)
   self.assertIn('next_action stage_smoke',enabled['context'][0]['content'])
   self.assertEqual(show(root,'forgotten','core_memory',workflow_policy=True)['context'],[])
   self.assertEqual(show(root,'constraint','ordinary_tools',workflow_policy=True)['context'],CASES[0]['transcript'])
