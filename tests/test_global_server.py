import json, tempfile, threading, unittest
from pathlib import Path
from palimpsest.store import Store
from palimpsest.service import Service
from palimpsest.identity import Identity, Policy
from palimpsest.client import LocalClient, OfflineClient
from tests.retention_fixtures import repair_verified

class GlobalServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name)/'m.sqlite3', namespace='example-agent', workspace='global')
        self.service=Service(self.store)
        self.identity=Identity('example-agent','example-deployment','global')
        self.policy=Policy()

    def verified(self, row):
        # Store.remember persists explicit legacy provenance; the shared retrieval
        # gate refuses it until a real provenance_repair, so admit synthetic
        # fixtures through that lifecycle (owner-confirmed), not around it.
        return repair_verified(self.service, row, self.identity)

    def test_identity_policy_and_client_dispatch(self):
        self.assertEqual(self.policy.authorize(self.identity,'remember','global'),True)
        self.assertFalse(self.policy.authorize(self.identity,'remember','other-private'))
        c=LocalClient(self.service,self.identity,self.policy)
        f=self.verified(c.remember('Casey is the memory host.','test',visibility='global'))
        self.assertEqual(c.search('memory host')[0]['id'], f['id'])

    def test_visibility_private_to_owner(self):
        c=LocalClient(self.service,self.identity,self.policy)
        f=self.verified(c.remember('private deployment note','test',visibility='private'))
        other=LocalClient(self.service,Identity('claude','claude','global'),self.policy)
        self.assertEqual(other.search('private deployment note'),[])
        self.assertEqual(c.search('private deployment note')[0]['id'],f['id'])

    def test_offline_outbox_sync(self):
        c=OfflineClient(self.service,self.identity,self.policy,Path(self.tmp.name)/'outbox.jsonl')
        c.queue_remember('queued from Casey','offline')
        self.assertEqual(c.pending(),1)
        result=c.sync()
        self.assertEqual(result['applied'],1)
        self.assertEqual(c.pending(),0)
        queued=[row for row in self.store.list_facts() if row['content']=='queued from Casey']
        self.assertEqual(len(queued),1)
        self.verified(queued[0])
        self.assertTrue(LocalClient(self.service,self.identity,self.policy).search('queued Casey'))

if __name__=='__main__': unittest.main()


class RemoteClientContractTests(unittest.TestCase):
    def test_search_returns_result_rows_not_transport_envelope(self):
        from palimpsest.client import RemoteClient

        client = RemoteClient("http://example.invalid", "token", Identity("agent", "deployment", "global"))
        client._request = lambda operation, args: {
            "results": [{ "id": "fact-1", "content": "retrieval contract" }]
        }
        self.assertEqual(client.search("retrieval contract"), [
            {"id": "fact-1", "content": "retrieval contract"}
        ])
