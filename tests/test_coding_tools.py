import os, subprocess, tempfile, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service

class CodingToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.repo=Path(self.tmp.name)/"repo"; self.repo.mkdir()
        subprocess.run(["git","init","-q",str(self.repo)],check=True)
        (self.repo/"app.py").write_text("def greet(name):\n    return name\n")
        (self.repo/"test_app.py").write_text("from app import greet\ndef test_greet():\n    assert greet('x') == 'x'\n")
        subprocess.run(["git","-C",str(self.repo),"add","."],check=True)
        subprocess.run(["git","-C",str(self.repo),"-c","user.name=Test","-c","user.email=test@example.org","commit","-qm","init"],check=True)
        self.svc=Service(Store(Path(self.tmp.name)/"index.db"))
        self.svc.dispatch("code_index_repository",{"path":str(self.repo)})
    def test_context_bundle_is_scoped_grounded_and_bounded(self):
        out=self.svc.dispatch("code_task_context",{"repository":str(self.repo),"task":"greet", "max_bytes":3000})
        self.assertEqual(out["version"],"coding-context-v1")
        self.assertTrue(out["evidence"])
        self.assertLessEqual(len(__import__('json').dumps(out).encode()),3000)
        self.assertTrue(all(e["repository_path"]==str(self.repo) and e["grounded"] for e in out["evidence"]))
        self.assertTrue(out["likely_tests"])
    def test_context_abstains_for_unknown_task(self):
        out=self.svc.dispatch("code_task_context",{"repository":str(self.repo),"task":"quasarFrobnicator"})
        self.assertEqual(out["evidence"],[])
    def test_context_suppresses_dirty_snippet_without_refresh(self):
        (self.repo/"app.py").write_text("def changed():\n    return 2\n")
        out=self.svc.dispatch("code_task_context",{"repository":str(self.repo),"task":"greet"})
        self.assertFalse(any(e["file_path"]=="app.py" for e in out["evidence"]))
    def test_context_rejects_unindexed_repository(self):
        with self.assertRaises(ValueError):
            self.svc.dispatch("code_task_context",{"repository":str(Path(self.tmp.name)/"other"),"task":"greet"})

    @unittest.skipUnless(__import__("importlib.util",fromlist=["util"]).find_spec("tree_sitter_typescript"),"optional code extra not installed")
    def test_tree_parser_methods_multiline_and_no_comment_symbols(self):
        from palimpsest.parsers import extract_tree
        text="// function fake() {}\nclass Client {\n async send(\n msg\n ) { return fetch(msg); }\n}\n"
        symbols,edges=extract_tree(text,'client.ts','typescript')
        self.assertTrue(any(x['qualified_name']=='Client.send' and x['end_line']>x['line'] for x in symbols))
        self.assertFalse(any(x['name']=='fake' for x in symbols))
        self.assertTrue(any(x['target_name']=='fetch' for x in edges))
    def test_python_alias_keeps_qualified_target(self):
        symbols,edges=self.svc.code_index._extract_python("import app as service\ndef caller():\n    return service.greet('x')\n",'caller.py')
        self.assertTrue(any(x['target_name']=='app.greet' and x['kind']=='call' for x in edges))
    @unittest.skipUnless(all(__import__("importlib.util",fromlist=["util"]).find_spec("tree_sitter_"+x) for x in ("javascript","go","rust","java")),"optional code extra not installed")
    def test_tree_parser_language_matrix(self):
        from palimpsest.parsers import extract_tree
        samples={'javascript':('function hello(\n x\n) { return x; }','hello'),'go':('package main\nfunc Hello(x int) int { return x }','Hello'),'rust':('pub fn hello(x: i32) -> i32 { x }','hello'),'java':('class Client { public int hello(int x) { return x; } }','hello')}
        for language,(text,name) in samples.items():
            symbols,_=extract_tree(text,'app',language)
            self.assertTrue(any(s['name']==name for s in symbols),language)

    def test_freshness_refreshes_only_changed_file(self):
        from palimpsest.coding import CodingTools
        tools=CodingTools(self.svc)
        (self.repo/"app.py").write_text("def new_greet(name):\n    return name\n")
        status=tools.freshness(str(self.repo))
        self.assertIn('app.py',status['stale_files'])
        result=self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        self.assertEqual(result['files_indexed'],1)
        self.assertTrue(self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'new_greet'})['evidence'])
    def test_auto_refresh_is_server_policy_not_tool_argument(self):
        from unittest.mock import patch
        (self.repo/"app.py").write_text("def new_greet(name):\n    return name\n")
        with patch.dict(os.environ,{'PALIMPSEST_CODE_AUTO_REFRESH':'1'}):
            out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'new_greet'})
        self.assertTrue(any(e['symbol']=='new_greet' for e in out['evidence']))
        self.assertEqual(out['freshness']['stale_files'],[])
    def test_index_rejects_external_symlink(self):
        outside=Path(self.tmp.name)/'outside.py'; outside.write_text('def leaked(): pass\n')
        link=self.repo/'link.py'; link.symlink_to(outside)
        subprocess.run(['git','-C',str(self.repo),'add','link.py'],check=True)
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        self.assertFalse(self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'leaked'})['evidence'])

    def test_change_analysis_includes_worktree_and_heuristic_test_gaps(self):
        (self.repo/'app.py').write_text('def greet(name):\n    return name.upper()\n\ndef untouched(): return 1\n')
        out=self.svc.dispatch('code_change_analysis',{'repository':str(self.repo)})
        self.assertIn('app.py',out['changed_files'])
        self.assertTrue(out['symbols'])
        self.assertIn('test_app.py',[x['file_path'] for x in out['suggested_tests']])
        self.assertTrue(all(x['basis']=='heuristic' for x in out['test_gaps']))
        self.assertFalse(out['coverage_measured'])
    def test_change_analysis_rejects_invalid_revision(self):
        with self.assertRaises(ValueError): self.svc.dispatch('code_change_analysis',{'repository':str(self.repo),'base_revision':'--evil'})
    def test_context_never_uses_most_recent_other_repo(self):
        other=Path(self.tmp.name)/'other';other.mkdir()
        subprocess.run(['git','init','-q',str(other)],check=True)
        (other/'other.py').write_text('def greet(): return "other"\n')
        subprocess.run(['git','-C',str(other),'add','.'],check=True)
        subprocess.run(['git','-C',str(other),'-c','user.name=T','-c','user.email=t@example.invalid','commit','-qm','other'],check=True)
        self.svc.dispatch('code_index_repository',{'path':str(other)})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertTrue(all(e['repository_path']==str(self.repo) for e in out['evidence']))

    def test_deleted_linked_decision_is_not_injected(self):
        memory=self.svc.dispatch('remember',{'content':'greet behavior decision','source':'explicit'})
        revision=self.svc.code_index.status(str(self.repo))['repository']['revision']
        self.svc.dispatch('code_link_memory',{'memory_id':memory['id'],'repository':str(self.repo),'path':'app.py','line':1,'revision':revision})
        self.svc.dispatch('forget',{'id':memory['id']})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertEqual(out['linked_decisions'],[])
    def test_ineligible_links_do_not_consume_linked_decision_limit(self):
        revision=self.svc.code_index.status(str(self.repo))['repository']['revision']
        for i in range(25):
            forgotten=self.svc.dispatch('remember',{'content':f'greet obsolete decision {i}','source':'explicit'})
            self.svc.dispatch('code_link_memory',{'memory_id':forgotten['id'],'repository':str(self.repo),'path':'app.py','line':1,'revision':revision})
            self.svc.dispatch('forget',{'id':forgotten['id']})
        live=self.svc.dispatch('remember',{'content':'greet live decision','source':'explicit'})
        repair=self.svc.dispatch('provenance_repair',{'id':live['id'],'user_confirmed':True})
        self.assertTrue(repair['repair_applied'])
        self.svc.dispatch('code_link_memory',{'memory_id':live['id'],'repository':str(self.repo),'path':'app.py','line':1,'revision':revision})
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','limit':1})
        self.assertEqual([d['memory_id'] for d in out['linked_decisions']],[live['id']])
    def test_eligible_older_link_is_found_after_1000_newer_ineligible_links(self):
        revision=self.svc.code_index.status(str(self.repo))['repository']['revision']
        live=self.svc.dispatch('remember',{'content':'greet live decision','source':'explicit'})
        repair=self.svc.dispatch('provenance_repair',{'id':live['id'],'user_confirmed':True})
        self.assertTrue(repair['repair_applied'])
        self.svc.dispatch('code_link_memory',{'memory_id':live['id'],'repository':str(self.repo),'path':'app.py','line':1,'revision':revision})
        with self.svc.code_index._conn() as db:
            template=db.execute("SELECT * FROM code_memory_links WHERE memory_id=?",(live['id'],)).fetchone()
            for i in range(1000):  # newer grounded links whose memories are not retrievable
                db.execute("INSERT INTO code_memory_links(namespace,workspace,memory_id,repository_id,file_id,path,line,revision,content_hash,relation,agent,deployment,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'grounded')",(template['namespace'],template['workspace'],f'missing-{i}',template['repository_id'],template['file_id'],template['path'],template['line'],template['revision'],template['content_hash'],template['relation'],template['agent'],template['deployment']))
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','limit':1})
        self.assertEqual([d['memory_id'] for d in out['linked_decisions']],[live['id']])
    def test_context_budget_is_respected_for_large_dirty_status(self):
        for i in range(50): (self.repo/('untracked'+str(i)+'x'*80)).write_text('dirty')
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet','max_bytes':1500})
        self.assertLessEqual(len(__import__('json').dumps(out).encode()),1500)

    def test_qualified_call_does_not_guess_unrelated_module(self):
        (self.repo/'caller.py').write_text('import absent as svc\ndef caller(): return svc.greet()\n')
        subprocess.run(['git','-C',str(self.repo),'add','caller.py'],check=True)
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        refs=self.svc.code_index.references('greet')
        self.assertTrue(all(not x['resolved'] for x in refs if x['path']=='caller.py' and x['target_name']=='absent.greet'))
    def test_reindex_configuration_edges_are_idempotent(self):
        (self.repo/'pyproject.toml').write_text('[tool.demo]\nentry="app.greet"\n')
        subprocess.run(['git','-C',str(self.repo),'add','pyproject.toml'],check=True)
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        before=self.svc.code_index.status(str(self.repo))['edge_count']
        self.svc.dispatch('code_refresh',{'repository':str(self.repo)})
        self.assertEqual(before,self.svc.code_index.status(str(self.repo))['edge_count'])

    def test_context_repository_registration_is_memory_scope_bound(self):
        other=Service(Store(Path(self.tmp.name)/'index.db',namespace='different',workspace='other'))
        with self.assertRaises(ValueError): other.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
    def test_context_includes_recent_change_metadata(self):
        out=self.svc.dispatch('code_task_context',{'repository':str(self.repo),'task':'greet'})
        self.assertIn('recent_changes',out)
        self.assertTrue(out['recent_changes']['head_revision'])
