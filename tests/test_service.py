import unittest
from palimpsest.service import Service

class FakeStore:
    def search(self, query, limit=5, prefetch=False):
        return [{'id':'x','content':'Casey relay','source':'test','score':0.8}]
    def remember(self, **kwargs): return kwargs
    def health(self): return {'status':'ok'}

class ServiceTests(unittest.TestCase):
    def test_fixed_dispatch_and_scope(self):
        s=Service(FakeStore())
        s.engine_settings.retrieval_policy_rollback.active_policy=lambda: None
        self.assertEqual(s.dispatch('search',{'query':'Casey'})['results'][0]['source'],'test')
        with self.assertRaises(ValueError):s.dispatch('search',{'query':'Casey','namespace':'other'})
        with self.assertRaises(ValueError):s.dispatch('shell',{'command':'whoami'})
    def test_health_is_honest(self):
        h=Service(FakeStore()).dispatch('health',{})
        self.assertEqual(h['engine'],'Palimpsest')
        self.assertIn(h['retrieval'], ('fts5', 'fts5+entity', 'hybrid(fts5,bsc,entity)'))
        self.assertIn('freshness', h)
        self.assertIs(h['native_hms']['persistent_vectors'], False)
