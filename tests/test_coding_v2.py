import json, subprocess, unittest
from pathlib import Path
from tests import test_coding_tools
from palimpsest.coding_evaluation import run_evaluation

class CodingV2Tests(unittest.TestCase):
    setUp=test_coding_tools.CodingToolsTests.setUp
    def test_benchmark_isolation_and_definition_scoring(self):
        (self.repo/'answers.json').write_text(json.dumps({'query':'quasarFlux','expected':'greet'}))
        (self.repo/'README.md').write_text('greet is mentioned but not defined here')
        subprocess.run(['git','-C',str(self.repo),'add','.'],check=True)
        subprocess.run(['git','-C',str(self.repo),'-c','user.name=T','-c','user.email=t@e','commit','-qm','labels'],check=True)
        corpus={'version':'fixture-v2','excluded_paths':['answers.json'],'cases':[{'id':'unknown','query':'quasarFlux','expected_paths':[],'expected_tests':[],'required_symbol':None},{'id':'mention','query':'mentioned defined','expected_paths':['README.md'],'expected_tests':[],'required_symbol':'greet'}]}
        report=run_evaluation(str(self.repo),corpus=corpus,repeats=2)
        self.assertEqual(report['runner_version'],'coding-eval-v2')
        self.assertFalse(any('answers.json' in row['paths'] for row in report['rows']))
        self.assertTrue(all(row['abstained'] for row in report['rows'] if row['case_id']=='unknown'))
        self.assertFalse(any(row['required_symbol_found'] for row in report['rows'] if row['case_id']=='mention'))
        self.assertEqual(report['isolation']['excluded_paths'],['answers.json'])
        self.assertIn('warm_p95_ms',report['metrics']['palimpsest'])

    def test_context_packing_prefers_method_and_no_overlapping_ranges(self):
        (self.repo/'app.py').write_text('class Service:\n    def greet(self):\n        return "hello"\n\n    def unrelated(self):\n        return "other"\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'Service.greet'})
        evidence=out['evidence']; self.assertTrue(evidence)
        self.assertEqual(evidence[0]['symbol'],'Service.greet')
        for a in evidence:
            for b in evidence:
                if a is not b and a['file_path']==b['file_path']:
                    self.assertTrue(a['line_end']<b['line_start'] or b['line_end']<a['line_start'])
    def test_compact_and_expanded_are_bounded(self):
        (self.repo/'app.py').write_text('def greet():\n'+''.join('    x'+str(i)+' = '+str(i)+'\n' for i in range(40)))
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        compact=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','detail':'compact'})
        expanded=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','detail':'expanded'})
        self.assertLess(len(compact['evidence'][0]['snippet']),len(expanded['evidence'][0]['snippet']))
        self.assertLessEqual(len(json.dumps(compact).encode()),7000)
        with self.assertRaises(ValueError):self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','detail':'arbitrary'})

    def test_structured_ranking_matches_snake_camel_and_abstains_on_common_words(self):
        (self.repo/'app.py').write_text('def refresh_credentials():\n    return "ok"\n\ndef unrelated():\n    return "permission code service"\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'refreshCredentials'})
        self.assertEqual(out['evidence'][0]['symbol'],'refresh_credentials')
        self.assertTrue(any('identifier' in x for x in out['evidence'][0]['reasons']))
        empty=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'the code service'})
        self.assertEqual(empty['evidence'],[])
        self.assertEqual(empty['retrieval_status'],'insufficient_evidence')
    def test_context_candidate_index_tracks_changes_and_deletions(self):
        with self.svc.code_index._conn() as db:
            self.assertTrue(db.execute('SELECT COUNT(*) FROM code_context_documents').fetchone()[0])
        (self.repo/'app.py').write_text('def replacement_symbol(): return 1\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        self.assertFalse(self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})['evidence'] and any(e['file_path']=='app.py' for e in self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})['evidence']))
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'replacement_symbol'})
        self.assertEqual(out['evidence'][0]['symbol'],'replacement_symbol')

    def test_test_discovery_uses_resolved_qualified_edges(self):
        (self.repo/'app.py').write_text('class Registry:\n    def rotate(self): return 1\n')
        (self.repo/'test_app.py').write_text('from app import Registry as Alias\ndef test_rotate():\n    return Alias.rotate(None)\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        with self.svc.code_index._conn() as db:
            edge=db.execute("SELECT e.kind,e.target_name,e.line FROM code_edges e JOIN code_files f ON f.id=e.file_id WHERE f.path='test_app.py' AND e.resolution='resolved' AND e.kind='test' AND e.target_name='app.Registry.rotate' ORDER BY e.line LIMIT 1").fetchone()
            self.assertIsNotNone(edge, 'fixture must produce a real resolved source edge')
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'Registry.rotate'})
        self.assertIn('test_app.py',out['likely_tests'])
        proof=next(t for t in out['test_evidence'] if t['file_path']=='test_app.py')
        self.assertEqual(proof['basis'],'resolved_symbol')
        self.assertEqual(proof['target_symbol'],'Registry.rotate')
        self.assertEqual(proof['edge_kind'],edge['kind'])
        self.assertEqual(proof['edge_target'],edge['target_name'])
        self.assertEqual(proof['line'],edge['line'])
        self.assertEqual(proof['support'],'resolved_indexed_edge')
        self.assertFalse(proof['coverage_measured'])
    def test_no_signal_task_returns_no_test_impact_suggestions(self):
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'zxqv_no_matching_identifier_8493'})
        self.assertEqual(out['evidence'],[])
        self.assertEqual(out['likely_tests'],[])
        self.assertEqual(out['test_evidence'],[])
        self.assertEqual(out['retrieval_status'],'insufficient_evidence')

    def test_test_discovery_rejects_stale_and_ambiguous_reference(self):
        (self.repo/'test_app.py').write_text('from app import greet\ndef test_greet(): return greet("x")\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        (self.repo/'test_app.py').write_text('def changed_test(): pass\n')
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertNotIn('test_app.py',out['likely_tests'])
        self.assertFalse(any(t['file_path']=='test_app.py' for t in out['test_evidence']))

    def test_task_retrieval_reads_candidates_once_not_entire_repository(self):
        from unittest.mock import patch
        from palimpsest.coding import CodingTools
        for n in range(35): (self.repo/('extra'+str(n)+'.py')).write_text('def unrelated_'+str(n)+'(): return '+str(n)+'\n')
        subprocess.run(['git','-C',str(self.repo),'add','.'],check=True)
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        tools=CodingTools(self.svc)
        with patch.object(tools,'source',wraps=tools.source) as read:
            out=tools.task_context(str(self.repo),'greet')
        self.assertLess(read.call_count,8)
        self.assertFalse(out['freshness']['exhaustive'])
        self.assertIn('candidate_ms',out['timings'])
        self.assertEqual(out['retrieval_stats']['files_read'],len({c.args[1]['path'] for c in read.call_args_list}))
    def test_warm_retrieval_never_trusts_unchanged_stat_only(self):
        import os
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertTrue(out['evidence'])
        path=self.repo/'app.py';before=path.stat();text=path.read_text();path.write_text(text.replace('name','xxxx'))
        os.utime(path,ns=(before.st_atime_ns,before.st_mtime_ns))
        second=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertFalse(any(e['file_path']=='app.py' for e in second['evidence']))

    def test_baseline_ranges_describe_actual_snippet_lines(self):
        from palimpsest.coding_evaluation import baseline
        rows=baseline(self.repo,self.svc.code_index,'greet')
        for row in rows:
            lines=(self.repo/row['file_path']).read_text().splitlines()
            self.assertEqual(row['snippet'],'\n'.join(lines[row['line_start']-1:row['line_end']]))

    def test_evaluation_stale_gate_probes_previously_retrieved_symbol(self):
        corpus={'version':'probe-v1','cases':[{'id':'greet','query':'Registry.greet','expected_paths':['app.py'],'expected_tests':[],'required_symbol':'greet'}]}
        report=run_evaluation(self.repo,corpus=corpus,repeats=2)
        self.assertTrue(report['stale_probe']['grounded_before'])
        self.assertTrue(report['stale_probe']['exercised'])
        self.assertEqual(report['gates']['stale_snippets'],0)

    def test_real_aliased_qualified_reference_is_discovered_without_edge_injection(self):
        (self.repo/'app.py').write_text('class Registry:\n    def rotate(self): return 1\n')
        (self.repo/'test_app.py').write_text('from app import Registry as Alias\ndef test_rotate():\n    return Alias.rotate(None)\n')
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'Registry.rotate'})
        self.assertIn('test_app.py',out['likely_tests'])
        self.assertTrue(any(t['basis']=='resolved_symbol' and t['target_symbol']=='Registry.rotate' for t in out['test_evidence']))

    def test_ambiguous_bare_reference_does_not_create_test_proof(self):
        (self.repo/'other.py').write_text('def greet(name): return name\n')
        (self.repo/'test_app.py').write_text('def test_unknown(): return greet("x")\n')
        subprocess.run(['git','-C',str(self.repo),'add','.'],check=True)
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertNotIn('test_app.py',out['likely_tests'])
        self.assertFalse(any(t['file_path']=='test_app.py' for t in out['test_evidence']))
