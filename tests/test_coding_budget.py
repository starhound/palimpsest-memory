"""Exact serialized byte budget for code_task_context.

Regression for the post-trim status bug: the trim loop measured the payload with
the pre-trim ``retrieval_status`` and only afterwards rewrote it from the final
evidence, so ``supported`` -> ``insufficient_evidence`` could grow a payload that
had already been accepted as within budget. The invariant tested here is
``len(json.dumps(out).encode()) <= budget`` for the exact object returned.
"""
import json, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock
import palimpsest.coding as coding
from palimpsest.store import Store
from palimpsest.service import Service

STATUS_GROWTH=len('insufficient_evidence')-len('supported')
TRIMMED_LISTS=('linked_decisions','dependents','test_evidence','likely_tests','evidence')

def _git(repo,*args):
    subprocess.run(['git','-C',str(repo),'-c','user.name=Test','-c','user.email=test@example.org',*args],check=True)

def size(out): return len(json.dumps(out).encode())

class CodingContextBudgetTests(unittest.TestCase):
    def make(self, root, dirty=40, pad='x'*40, unicode_names=False, db=None):
        repo=root/'repo'; repo.mkdir(parents=True)
        subprocess.run(['git','init','-q',str(repo)],check=True)
        (repo/'app.py').write_text('def greet(name):\n    return name\n')
        (repo/'test_app.py').write_text("from app import greet\ndef test_greet():\n    assert greet('x') == 'x'\n")
        _git(repo,'add','.'); _git(repo,'commit','-qm','init')
        # Untracked files pad freshness.dirty_entries so metadata alone sits above the 1500-byte floor
        # independently of the random tempdir path length.
        for i in range(dirty):
            (repo/(('\u00fcn\u00efc\u00f6d\u00e9_\u2713_' if unicode_names else 'dirty_')+f'{i:02d}_'+pad)).write_text('dirty')
        svc=Service(Store(db or root/'index.db'))
        svc.dispatch('code_index_repository',{'path':str(repo)})
        return svc,repo
    def context(self, svc, repo, budget):
        return svc.dispatch('code_task_context',{'repository':str(repo),'task':'greet','max_bytes':budget})
    def assert_contract(self, out, budget):
        self.assertLessEqual(size(out),budget,f'budget={budget} size={size(out)}')
        self.assertEqual(out['retrieval_status'],'supported' if out['evidence'] else 'insufficient_evidence',f'budget={budget}')

    def test_status_finalisation_cannot_exceed_budget_at_exact_transition(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        svc,repo=self.make(Path(tmp.name))
        # Frozen clock: timings serialize identically on every call, so sizes are exact, not jittered.
        with mock.patch.object(coding.time,'perf_counter',return_value=0.0):
            full=self.context(svc,repo,7000)
            self.assertTrue(full['evidence']); self.assertEqual(full['retrieval_status'],'supported')
            # Payload immediately after the trim loop removes the last evidence item, still carrying
            # the pre-trim status: the exact point where the old code stopped measuring.
            bare=json.loads(json.dumps(full))
            for key in TRIMMED_LISTS: bare[key]=[]
            bare['truncated']=True; bare['retrieval_status']='supported'
            transition=size(bare)
            self.assertGreaterEqual(transition,1500,'fixture must keep metadata above the budget floor')
            self.assertLess(transition,size(full))
            # Evidence survives when it fits: the real status is preserved, not downgraded.
            kept=self.context(svc,repo,size(full))
            self.assert_contract(kept,size(full)); self.assertEqual(kept['retrieval_status'],'supported')
            # Sweep every budget around the transition; the exact object returned must fit.
            for budget in range(transition-STATUS_GROWTH,transition+STATUS_GROWTH+1):
                out=self.context(svc,repo,budget)
                self.assert_contract(out,budget); self.assertTrue(out['truncated'])
            dropped=self.context(svc,repo,transition)
            self.assertEqual(dropped['evidence'],[]); self.assertEqual(dropped['retrieval_status'],'insufficient_evidence')
            self.assertLessEqual(size(dropped),transition)

    def test_test_suggestions_are_removed_when_their_provenance_is_trimmed(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        svc,repo=self.make(Path(tmp.name),dirty=0)
        full=self.context(svc,repo,7000)
        self.assertTrue(full['test_evidence'])
        for budget in range(1500,size(full)+1):
            out=self.context(svc,repo,budget)
            self.assert_contract(out,budget)
            cited_tests={row['file_path'] for row in out['test_evidence']}
            self.assertTrue(set(out['likely_tests']) <= cited_tests)

    def test_unicode_metadata_and_long_paths_stay_within_budget(self):
        # Force a long temporary parent even on CI's short /dev/shm root.
        tmp=tempfile.TemporaryDirectory(prefix='budget-'+('t'*80)); self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)/('p'*120)/('q'*120)/('r'*120)
        # Keep SQLite's own filename below its platform path limit.
        svc,repo=self.make(root,dirty=12,pad='\u00fc'*12,unicode_names=True,db=Path(tmp.name)/'index.db')
        # Exact serialized metadata grows with the absolute repository path.
        # 1500 is an API floor, not a promise that every repository fits there.
        with mock.patch.object(coding.time,'perf_counter',return_value=0.0):
            full=self.context(svc,repo,7000)
            self.assertTrue(full['evidence'])
            self.assertTrue(any('\u2713' in entry for entry in full['freshness']['dirty_entries']))
            minimum=json.loads(json.dumps(full))
            for key in TRIMMED_LISTS: minimum[key]=[]
            for key in ('dirty_entries','stale_files'): minimum['freshness'][key]=[]
            minimum['recent_changes']['changed_files']=[]
            minimum['truncated']=True
            minimum['retrieval_status']='insufficient_evidence'
            floor=max(1500,size(minimum))
            self.assertGreater(floor,1500,'fixture must exercise an impossible API-floor envelope')
            self.assertLess(floor,size(full),'fixture must retain a nonempty trimming sweep')
            with self.assertRaisesRegex(ValueError,'context metadata exceeds budget'):
                self.context(svc,repo,floor-1)
            smallest=self.context(svc,repo,floor)
            self.assert_contract(smallest,floor)
            self.assertEqual(smallest['evidence'],[])
            self.assertTrue(smallest['freshness']['dirty'])
            for budget in range(floor,size(full)+1,11):
                self.assert_contract(self.context(svc,repo,budget),budget)
            kept=self.context(svc,repo,size(full))
            self.assert_contract(kept,size(full))
            self.assertEqual(kept,full)

    def test_impossible_metadata_fails_closed_instead_of_overshooting(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        for _ in range(6): root=root/('z'*200)
        # Only the repository lives at the deep path; sqlite itself cannot open a >1000-char file path.
        svc,repo=self.make(root,dirty=0,db=Path(tmp.name)/'index.db')
        with self.assertRaisesRegex(ValueError,'exceeds budget'):
            self.context(svc,repo,1500)

if __name__=='__main__': unittest.main()
