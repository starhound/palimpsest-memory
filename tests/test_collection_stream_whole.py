"""Whole collection subscription reuses scoped authority, never graph-page limits."""
import json,subprocess,sys,unittest
from tests import test_collection_stream as base
from tests.retention_fixtures import remember_verified

class WholeStreamTests(unittest.TestCase):
 setUp=base.CollectionStreamTests.setUp
 tearDown=base.CollectionStreamTests.tearDown
 manager=base.CollectionStreamTests.manager
 def test_whole_receipts_beyond_first_window_and_change_invalidation(self):
  for i in range(25):remember_verified(self.store,f"Padding {i}","fixture")
  last=remember_verified(self.store,"Distant sapphire evidence","fixture")
  m=self.manager();opened=m.execute({"action":"open","overview_page":0},self.p,"stream-one")
  self.assertFalse(opened['inventory_resync']);self.assertRegex(opened['inventory_fingerprint'],r'^[a-f0-9]{64}$');self.assertNotIn('graph',opened);self.assertEqual(opened['population'],'whole-authorized-inventory')
  code="from palimpsest.service import Service;from palimpsest.store import Store;import sys;s=Service(Store(sys.argv[1],namespace='n',workspace='w'),require_principal=True);p=s.security.authenticate('stream-two');assert s.dispatch('search',{'query':'Distant sapphire'},principal=p)['results']"
  subprocess.run([sys.executable,'-c',code,str(self.path)],check=True,capture_output=True,timeout=15)
  poll=lambda:m.execute({'action':'poll','subscription_id':opened['subscription_id']},self.p,'stream-one',wait=0)
  result=poll();self.assertFalse(result['inventory_resync']);self.assertEqual(result['inventory_fingerprint'],opened['inventory_fingerprint']);self.assertTrue(result['activity']['events']);self.assertNotIn(last['id'],json.dumps(result));self.assertNotIn('sapphire',json.dumps(result))
  remember_verified(self.store,'New outside window','fixture');self.assertTrue(poll()['inventory_resync'])
  self.store.forget(last['id']);self.assertTrue(poll()['inventory_resync']);self.assertEqual(poll()['activity']['events'],[])
 def test_whole_does_not_pulse_private_expired_or_legacy(self):
  hidden=remember_verified(self.store,'Secret violet','fixture',visibility='private',owner_agent='bob',owner_deployment='two')
  m=self.manager();opened=m.execute({'action':'open','overview_page':0},self.p,'stream-one')
  self.service.dispatch('search',{'query':'Secret violet'},principal=self.other)
  batch=m.execute({'action':'poll','subscription_id':opened['subscription_id']},self.p,'stream-one',wait=0)
  self.assertFalse(batch['activity']['events']);self.assertNotIn(hidden['id'],json.dumps(batch))
  self.service.dispatch('search',{'query':'Cobalt'},principal=self.other);self.service.research.set_retention(self.row['id'],'2000-01-01T00:00:00Z')
  batch=m.execute({'action':'poll','subscription_id':opened['subscription_id']},self.p,'stream-one',wait=0);self.assertFalse(batch['activity']['events']);self.assertTrue(batch['inventory_resync'])

 def test_oversized_metadata_refused_before_row_materialization(self):
  with self.store._connection() as db:db.execute("UPDATE memories SET source=? WHERE id=?",('x'*4000001,self.row['id']))
  with self.assertRaises(ValueError):self.manager().execute({'action':'open','overview_page':0},self.p,'stream-one')
