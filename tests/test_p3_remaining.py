import os
import tempfile
import unittest
from palimpsest.store import Store
from palimpsest.service import Service
from contracts.operations import REGISTRY

class P3RemainingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.svc = Service(Store(os.path.join(self.tmp.name, 'db.sqlite3'), namespace='n', workspace='w'))
    def tearDown(self):
        self.tmp.cleanup()
    def test_reconsolidation_event_is_scoped_idempotent_and_readable(self):
        fact = self.svc.dispatch('remember', {'content':'fact', 'source':'test'})
        ep = self.svc.dispatch('decide', {'action':'act', 'outcome_note':'ok', 'cited_fact_ids':[fact['id']]})
        first = self.svc.dispatch('reconsolidate', {'episode_id':ep['id'], 'positive':True, 'request_id':'req-1', 'actor':'test', 'policy_version':'p1'})
        again = self.svc.dispatch('reconsolidate', {'episode_id':ep['id'], 'positive':True, 'request_id':'req-1', 'actor':'test', 'policy_version':'p1'})
        self.assertFalse(first['idempotent']); self.assertTrue(again['idempotent'])
        events = self.svc.dispatch('reconsolidation_events', {'episode_id':ep['id'], 'limit':10})['results']
        self.assertEqual(len(events), 1); self.assertEqual(events[0]['policy_version'], 'p1')
    def test_mcp_registry_has_dedicated_p3_operations(self):
        for name in ('clarification_answer','clarification_resolve','clarification_defer','clarification_reopen','clarifications','learning_feedback','learning_summary','inspect_context','reconsolidation_events','code_link_memory','code_memory_links'):
            self.assertIn(name, REGISTRY)

if __name__ == '__main__': unittest.main()
