"""An explicit reviewed workflow label alias, never default identifier folding."""
import tempfile,unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity

POLICY={'version':'query-expansion-v2','aliases':['workflow-next-action']}
class WorkflowFieldTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'memory.sqlite3',namespace='n',workspace='w')
        self.service=Service(self.store,require_principal=True);self.principal=Identity('a','d','w')
    def put(self,content,**kw):
        r=self.store.remember(content,'synthetic:workflow',t_valid='2026-01-01T00:00:00Z',**kw)
        self.store.provenance_repair(r['id'],user_confirmed=True);return r
    def search(self,q,**kw):
        return self.service.dispatch('search_hybrid',dict(query=q,limit=5,prefetch=True,expansion_policy=POLICY,**kw),principal=self.principal)['results']
    def test_explicit_policy_recovers_same_frozen_workflow_query(self):
        row=self.put('Cedar unfinished ticket C-17: backup verified; next_action stage_smoke; owner Nia; status pending.')
        q='Cedar unfinished ticket next action'
        self.assertEqual(self.store.search(q),[])
        self.assertEqual([r['id'] for r in self.search(q)],[row['id']])
        self.assertEqual(self.search(q)[0]['expansion_retrieval']['aliases'],['workflow-next-action'])

    def test_default_and_v1_do_not_acquire_identifier_equivalence(self):
        self.put('Cedar unfinished ticket next_action stage_smoke.')
        q='Cedar unfinished ticket next action'
        self.assertEqual(self.store.search(q),[])
        with self.assertRaises(ValueError):
            self.store.search(q,expansion_policy={'version':'query-expansion-v1','aliases':['workflow-next-action']})

    def test_exact_authorized_result_wins_without_expansion(self):
        exact=self.put('Cedar unfinished ticket next action stage_smoke.')
        self.put('Cedar unfinished ticket next_action other_action.')
        result=self.search('Cedar unfinished ticket next action')
        self.assertEqual([r['id'] for r in result],[exact['id']])
        self.assertEqual(result[0]['expansion_retrieval']['method'],'exact')

    def test_reverse_equivalence_is_also_explicit(self):
        row=self.put('Cedar unfinished ticket next action stage_smoke.')
        self.assertEqual([r['id'] for r in self.search('Cedar unfinished ticket next_action')],[row['id']])

    def test_quotes_paths_case_and_ambiguous_constraints_refused(self):
        for q in ['Cedar ticket "next action"','Cedar ticket `next_action`','Cedar ticket /next_action','Cedar ticket Next_Action','Cedar ticket next action next_action','Cedar next action']:
            with self.subTest(q=q),self.assertRaises(ValueError):self.search(q)

    def test_literal_evidence_does_not_supply_workflow_alias(self):
        for content in ['Cedar ticket "next_action" stage_smoke.','Cedar ticket /next_action stage_smoke.','Cedar ticket prefix_next_action stage_smoke.','Cedar ticket NEXT_ACTION stage_smoke.']:
            self.put(content)
        self.assertEqual(self.search('Cedar ticket next action'),[])

    def test_missing_subject_or_predicate_cannot_be_supplied_by_disconnected_facts(self):
        self.put('Cedar unfinished ticket status pending.')
        self.put('Birch unfinished ticket next_action stage_smoke.')
        self.assertEqual(self.search('Cedar unfinished ticket next action'),[])
        self.assertEqual(self.search('Cedar unfinished ticket next action azimuth'),[])

    def test_forget_foreign_and_stale_evidence_remain_excluded(self):
        row=self.put('Cedar unfinished ticket next_action stage_smoke.')
        self.assertTrue(self.search('Cedar unfinished ticket next action'))
        self.store.forget(row['id'],request_id='forgotten')
        self.assertEqual(self.search('Cedar unfinished ticket next action'),[])
        self.put('Cedar unfinished ticket next_action stage_smoke.',visibility='private',owner_agent='other',owner_deployment='other')
        self.assertEqual(self.search('Cedar unfinished ticket next action'),[])

    def test_work_bounds_types_and_single_rule_are_enforced(self):
        self.put('Cedar ticket next_action stage_smoke.')
        for delta in [{'max_work':True},{'max_work':2000001},{'candidate_limit':65},{'aliases':['workflow-next-action','postgres-engine']},{'aliases':['arbitrary']}]:
            with self.subTest(delta=delta),self.assertRaises(ValueError):
                self.store.search('Cedar ticket next action',expansion_policy=dict(POLICY,**delta))
        with self.assertRaises(ValueError):self.store.search('Cedar ticket next action',expansion_policy=dict(POLICY,max_work=1))
