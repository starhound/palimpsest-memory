import json, tempfile, threading, unittest
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from adapters.global_http import serve
from palimpsest.client import OfflineClient
from palimpsest.identity import Identity, Policy
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import repair_verified

class P0SecurityTests(unittest.TestCase):
    def test_http_rejects_spoofed_identity_headers(self):
        with tempfile.TemporaryDirectory() as d:
            srv=serve(Path(d)/"m.db", "127.0.0.1", 0, "tok", agent="casey", deployment="prod", workspace="global")
            t=threading.Thread(target=srv.serve_forever,daemon=True); t.start(); self.addCleanup(srv.shutdown); self.addCleanup(srv.server_close)
            u=f"http://127.0.0.1:{srv.server_port}/v1/dispatch"
            body=json.dumps({"operation":"health","args":{}}).encode()
            h={"Authorization":"Bearer tok","X-Palimpsest-Agent":"attacker","Content-Type":"application/json"}
            with self.assertRaises(HTTPError) as cm: urlopen(Request(u,data=body,headers=h))
            self.addCleanup(cm.exception.close)
            self.assertEqual(cm.exception.code,403)

    def test_private_memory_is_sql_scoped_for_search_and_mutation(self):
        with tempfile.TemporaryDirectory() as d:
            s=Service(Store(Path(d)/"m.db",namespace="n",workspace="global"), require_principal=True)
            a=Identity("alice","deploy","global"); b=Identity("bob","deploy","global")
            fa=s.dispatch("remember", {"content":"alice secret","source":"note","visibility":"private"}, principal=a)
            self.assertEqual(s.dispatch("search", {"query":"alice secret"}, principal=b)["results"], [])
            with self.assertRaises(ValueError): s.dispatch("inspect", {"id":fa["id"]}, principal=b)
            with self.assertRaises(ValueError): s.dispatch("forget", {"id":fa["id"]}, principal=b)
            self.assertEqual(s.dispatch("inspect", {"id":fa["id"]}, principal=a)["id"], fa["id"])

    def test_evidence_digest_is_scoped(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"m.db"; a=Service(Store(path,namespace="n",workspace="a")); b=Service(Store(path,namespace="n",workspace="b"))
            x=a.dispatch("evidence_append", {"content":"same","source":"src"}); y=b.dispatch("evidence_append", {"content":"same","source":"src"})
            self.assertNotEqual(x["id"], y["id"]); self.assertEqual(len(a.dispatch("evidence_list",{})["results"]),1); self.assertEqual(len(b.dispatch("evidence_list",{})["results"]),1)

    def test_offline_private_replay_preserves_owner_and_visibility_idempotently(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"m.db"; s=Service(Store(path,namespace="n",workspace="global"), require_principal=True); ident=Identity("alice","deploy","global")
            c=OfflineClient(s,ident,Policy(),Path(d)/"outbox")
            c.queue_remember("offline secret","note",visibility="private"); self.assertEqual(c.sync()["applied"],1); self.assertEqual(c.sync()["applied"],0)
            # Replayed rows carry explicit legacy provenance; admit through the
            # owner's real provenance_repair so the private row stays owner-scoped.
            queued=[row for row in s.store.list_facts() if row["content"]=="offline secret"]; self.assertEqual(len(queued),1)
            repair_verified(s, queued[0], ident)
            rows=s.dispatch("search", {"query":"offline secret"}, principal=ident)["results"]; self.assertEqual(len(rows),1); self.assertEqual(rows[0]["visibility"],"private"); self.assertEqual(rows[0]["owner_agent"],"alice")

if __name__=="__main__": unittest.main()
