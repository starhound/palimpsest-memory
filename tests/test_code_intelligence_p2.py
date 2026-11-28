import os, subprocess, tempfile, shutil, unittest
from palimpsest.code_index import CodeIndex
from palimpsest.service import Service
from palimpsest.store import Store

class P2CodeIntelligenceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.mkdtemp(); self.repo=os.path.join(self.tmp,"repo"); os.mkdir(self.repo); subprocess.run(["git","init","-q"],cwd=self.repo,check=True); self.db=os.path.join(self.tmp,"db.sqlite3")
 def tearDown(self): shutil.rmtree(self.tmp)
 def commit(self, files):
  for n,t in files.items():
   p=os.path.join(self.repo,n); os.makedirs(os.path.dirname(p),exist_ok=True);
   with open(p, "w") as output: output.write(t)
  subprocess.run(["git","add","."],cwd=self.repo,check=True); subprocess.run(["git","-c","user.email=t@e","-c","user.name=t","commit","-qm","snapshot"],cwd=self.repo,check=True)
 def test_resolves_qualified_imports_and_unresolved_names_with_precision(self):
  self.commit({"pkg/a.py":"def leaf():\n return 1\n", "pkg/b.py":"from pkg.a import leaf\ndef call():\n return leaf()\n return missing()\n"})
  idx=CodeIndex(Store(self.db)); idx.index_repository(self.repo)
  refs=idx.references("leaf"); self.assertTrue(any(x["resolved"] for x in refs if x["kind"]=="call")); self.assertTrue(any(x["kind"]=="unresolved" for x in idx.references("missing")))
 def test_test_and_configuration_edges_and_impact_metadata(self):
  self.commit({"app.py":"def run():\n return 1\n", "tests/test_app.py":"from app import run\ndef test_run():\n assert run() == 1\n", "pyproject.toml":"[tool.demo]\nentry = 'app.run'\n"})
  idx=CodeIndex(Store(self.db)); idx.index_repository(self.repo); impact=idx.impact("run")["results"]
  self.assertTrue(any(x["kind"]=="test" for x in impact)); self.assertTrue(any(x["kind"]=="configuration" for x in impact)); self.commit({"app.py":"def run():\n return 2\n"}); self.assertIn("precision", idx.review_context())
 def test_code_memory_link_is_scoped_and_invalidates(self):
  self.commit({"app.py":"def run():\n return 1\n"}); s=Store(self.db,namespace="n",workspace="w"); idx=CodeIndex(s); rev=idx.index_repository(self.repo)["revision"]
  svc=Service(s,require_principal=True)
  class P: agent="a"; deployment="d"; workspace="w"
  memory=svc.dispatch("remember",{"content":"Run decision evidence","source":"user"},principal=P())
  link=svc.dispatch("code_link_memory",{"memory_id":memory["id"],"repository":self.repo,"path":"app.py","line":1,"revision":rev},principal=P())
  self.assertEqual(link["status"],"grounded")
  with open(os.path.join(self.repo,"app.py"),"a") as output: output.write("\n# changed\n")
  self.assertEqual(svc.dispatch("code_link_memory",{"memory_id":memory["id"],"repository":self.repo,"path":"app.py","line":1,"revision":rev},principal=P())["status"],"stale")
  svc.dispatch("forget",{"id":memory["id"]},principal=P())
  with self.assertRaisesRegex(ValueError,"memory not available"):
   svc.dispatch("code_link_memory",{"memory_id":memory["id"],"repository":self.repo,"path":"app.py","line":1,"revision":rev},principal=P())
