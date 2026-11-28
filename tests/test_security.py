import json
import tempfile
import unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.security import CredentialRegistry, AuthenticationError, RoleError

class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=Store(Path(self.tmp.name)/"m.sqlite3", namespace="n", workspace="w")
        self.registry=CredentialRegistry(self.store)
        self.admin_data=self.registry.provision("control","prod","w","admin",token="admin-secret")
        self.agent_data=self.registry.provision("agent-a","prod","w","agent",token="agent-secret")
        self.rw_data=self.registry.provision("writer","prod","w","read-write",token="writer-secret")
        self.admin=self.registry.authenticate("admin-secret")
        self.agent=self.registry.authenticate("agent-secret")
        self.writer=self.registry.authenticate("writer-secret")
    def tearDown(self): self.tmp.cleanup()
    def test_hashes_and_principal_attribution_never_store_secret(self):
        with self.store._connection() as db:
            raw=db.execute("SELECT token_hash FROM credentials").fetchall()
            self.assertTrue(all("secret" not in r[0] for r in raw))
        svc=Service(self.store,require_principal=True)
        row=svc.dispatch("remember",{"content":"agent private","source":"test","visibility":"private"},principal=self.writer)
        events=svc.dispatch("audit_list",{"limit":20},principal=self.writer)
        self.assertTrue(any(e["principal"].startswith("writer/prod") for e in events["results"]))
        self.assertNotIn("writer-secret", json.dumps(events))
    def test_workspace_and_visibility_isolation(self):
        svc=Service(self.store,require_principal=True)
        svc.dispatch("remember",{"content":"only writer","source":"x","visibility":"private"},principal=self.writer)
        self.assertEqual(svc.dispatch("search",{"query":"only writer"},principal=self.agent)["results"],[])
        other=CredentialRegistry(Store(Path(self.tmp.name)/"other.sqlite3",namespace="n",workspace="other"))
        foreign=other.provision("foreign","prod","other","agent",token="foreign-secret")
        with self.assertRaises(RoleError): svc.dispatch("search",{"query":"only"},principal=other.authenticate("foreign-secret"))
    def test_role_enforcement_rotation_and_revocation(self):
        svc=Service(self.store,require_principal=True)
        with self.assertRaises(RoleError): svc.dispatch("remember",{"content":"no","source":"x"},principal=self.agent)
        created=svc.dispatch("credential_create",{"agent":"new","deployment":"prod","workspace":"w","role":"agent"},principal=self.admin)
        self.assertEqual(self.registry.authenticate(created["token"]).agent,"new")
        rotated=svc.dispatch("credential_rotate",{"credential_id":created["credential_id"]},principal=self.admin)
        with self.assertRaises(AuthenticationError): self.registry.authenticate(created["token"])
        self.assertEqual(self.registry.authenticate(rotated["token"]).agent,"new")
        svc.dispatch("credential_revoke",{"credential_id":rotated["credential_id"]},principal=self.admin)
        with self.assertRaises(AuthenticationError): self.registry.authenticate(rotated["token"])

if __name__ == "__main__": unittest.main()
