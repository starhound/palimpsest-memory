import tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch
from palimpsest.store import Store
from palimpsest.research import ResearchLayer
from palimpsest.vector_store import SQLiteVectorStore

class ResearchFeaturesTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict('os.environ', {
            'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'PALIMPSEST_LANGFUSE_ENABLED': '0', 'LANGFUSE_ENABLED': '0',
            'TMPDIR': tempfile.gettempdir(),
        }, clear=True)
        environment.start(); self.addCleanup(environment.stop)
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.s=Store(Path(self.tmp.name)/'m.sqlite3'); self.r=ResearchLayer(self.s)
    def test_gist_and_consolidation(self):
        a=self.s.remember('Casey is the LAN jump host for Cloud Hermes.', 'a')
        b=self.s.remember('Cloud Hermes reaches Casey through the private relay.', 'b')
        for row in (a, b):
            repair = self.s.provenance_repair(row['id'], user_confirmed=True)
            self.assertTrue(repair['repair_applied'])
        out=self.r.consolidate([a['id'],b['id']])
        self.assertIn('gist',out); self.assertTrue(out['source_ids'])
    def test_uncertainty_and_audit(self):
        f=self.s.remember('The relay uses port 22022.', 'a')
        out=self.r.set_uncertainty(f['id'], 0.35, 'single observation')
        self.assertEqual(out['confidence'],0.35)
        self.assertEqual(self.r.get_uncertainty(f['id'])['status'],'uncertain')
    def test_graph_and_clarification(self):
        f=self.s.remember('Casey runs Palimpsest.', 'a')
        q=self.r.enqueue_clarification('Is Casey still the active memory host?', [f['id']])
        self.assertEqual(self.r.clarifications()[0]['id'],q['id'])
        self.assertIn(f['id'], self.r.graph_walk(f['id']))
    def test_reconsolidation_redaction_retention(self):
        f=self.s.remember('Contact me at alice@example.com.', 'a')
        self.r.set_retention(f['id'], '2000-01-01T00:00:00Z')
        self.assertEqual(self.r.redact('Contact alice@example.com'), 'Contact [EMAIL_REDACTED]')
        with self.assertRaises(ValueError):
            self.r.purge_expired()
        preview = self.s.retention_preview(now='2026-01-01T00:00:00Z')
        result = self.s.retention_execute(now=preview['now'], policy_version=preview['policy_version'], preview_hash=preview['preview_hash'], confirmed=True, request_id='retention-regression')
        self.assertEqual(result['counts']['local_payloads_purged'], 1)
        self.assertEqual(self.s.inspect(f['id'])['content'], '')
    def test_explicit_remote_gpu_url_enables_provider_without_local_provider(self):
        provider = Mock(base_url='http://gpu.example.test:8000/v1')
        with patch.dict('os.environ', {'PALIMPSEST_EMBEDDING_ENABLED':'1', 'REMOTE_GPU_EMBEDDING_URL':provider.base_url, 'REMOTE_GPU_EMBEDDING_MODEL':'gpu-model', 'REMOTE_GPU_EMBEDDING_ALLOW_REMOTE':'1'}), \
                patch('palimpsest.embedding_provider.RemoteGPUEmbeddingProvider.from_environment', return_value=provider) as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore') as backend, \
                patch('palimpsest.embedding_provider.urlopen') as transport:
            layer=ResearchLayer(self.s)
        self.assertIs(layer.vector_provider, provider)
        self.assertEqual(layer.vector_provider.base_url, 'http://gpu.example.test:8000/v1')
        self.assertIs(layer.vector_store, backend.return_value)
        factory.assert_called_once_with()
        backend.assert_called_once_with(self.s._path + '.vectors.sqlite3')
        provider.embed.assert_not_called()
        transport.assert_not_called()
    def test_embed_current_memories_skips_unchanged_compatible_vectors(self):
        class Batch:
            model_id = "test-embed"
            dimension = 2
            vectors = ((1.0, 0.0),)
        class Provider:
            model_id = "test-embed"
            calls = 0
            def embed(self, texts):
                self.calls += 1
                return Batch()
        provider = Provider()
        self.r.vector_provider = provider
        self.r.vector_store = SQLiteVectorStore(str(Path(self.tmp.name)/"incremental-vectors.sqlite3"))
        self.addCleanup(self.r.vector_store.close)
        fact = self.s.remember("unchanged current memory", "test")

        first = self.r.embed_current_memories()
        second = self.r.embed_current_memories()

        self.assertEqual(first["embedded"], 1)
        self.assertEqual(second["embedded"], 0)
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(provider.calls, 1)

        vector, metadata = self.r.vector_store.get(fact["id"])
        metadata["model_id"] = "legacy-model"
        self.r.vector_store.upsert(fact["id"], vector, metadata)
        repaired = self.r.embed_current_memories()
        self.assertEqual(repaired["embedded"], 1)
        self.assertEqual(repaired["unchanged"], 0)
        self.assertEqual(provider.calls, 2)

    def test_embed_current_memories_reembeds_changed_content(self):
        class Batch:
            model_id = "test-embed"
            dimension = 2
            vectors = ((1.0, 0.0),)
        class Provider:
            model_id = "test-embed"
            calls = 0
            def embed(self, texts):
                self.calls += 1
                return Batch()
        provider = Provider()
        self.r.vector_provider = provider
        self.r.vector_store = SQLiteVectorStore(str(Path(self.tmp.name)/"changed-vectors.sqlite3"))
        self.addCleanup(self.r.vector_store.close)
        self.s.remember("memory before correction", "test")
        self.r.embed_current_memories()
        with self.s._connection() as db:
            memory_id = db.execute("SELECT id FROM memories WHERE content=?", ("memory before correction",)).fetchone()[0]
            db.execute("UPDATE memories SET content=? WHERE id=?", ("memory after correction", memory_id))

        out = self.r.embed_current_memories()

        self.assertEqual(out["embedded"], 1)
        self.assertEqual(out["unchanged"], 0)
        self.assertEqual(provider.calls, 2)

    def test_embed_current_memories_persists_versioned_vectors(self):
        class Batch:
            model_id = "test-embed"
            dimension = 2
            vectors = ((1.0, 0.0), (0.0, 1.0))
        class Provider:
            model_id = "test-embed"
            def embed(self, texts):
                self.texts = list(texts)
                return Batch()
        self.r.vector_provider = Provider()
        self.r.vector_store = SQLiteVectorStore(str(Path(self.tmp.name)/"current-vectors.sqlite3"))
        self.addCleanup(self.r.vector_store.close)
        self.s.remember("first current memory", "test")
        self.s.remember("second current memory", "test")
        out = self.r.embed_current_memories()
        self.assertEqual(out["status"], "embedded")
        self.assertEqual(out["embedded"], 2)
        self.assertEqual(out["model_id"], "test-embed")
        self.assertEqual(len(self.r.vector_store.search((1.0, 0.0), limit=10)), 2)

    def test_embed_current_memories_dispatch_replays_request_id(self):
        from palimpsest.service import Service
        from contracts.operations import IdempotencyConflict
        self.s.remember("dispatch request id memory", "test")
        service = Service(self.s)
        args = {"limit": 1000, "dry_run": True, "request_id": "embed-run-1"}

        first = service.dispatch("embed_current_memories", args)
        replay = service.dispatch("embed_current_memories", args)

        self.assertEqual(replay, first)
        with self.assertRaises(IdempotencyConflict):
            service.dispatch("embed_current_memories", {**args, "limit": 10})

    def test_embedding_merge_and_health(self):
        f=self.s.remember('Cloud Hermes uses Palimpsest.', 'a')
        repair = self.s.provenance_repair(f['id'], user_confirmed=True)
        self.assertTrue(repair['repair_applied'])
        self.assertTrue(self.r.embedding_search('Palimpsest', 3))
        self.assertIn('plan', self.r.merge_agents([{'id':'x','content':'same'}], [{'id':'y','content':'same'}]))
        self.assertEqual(self.r.research_health()['status'],'ok')

if __name__=='__main__': unittest.main()
