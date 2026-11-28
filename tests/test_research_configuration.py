"""ResearchLayer configuration precedence; synthetic DBs and no network."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from palimpsest.embedding_provider import RemoteGPUEmbeddingProvider
from palimpsest.research import ResearchLayer
from palimpsest.store import Store


class ResearchConfigurationTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            'PALIMPSEST_EMBEDDING_ENABLED': '0',
            'PALIMPSEST_MEMORY_BACKEND': 'deterministic',
            'PALIMPSEST_LANGFUSE_ENABLED': '0', 'LANGFUSE_ENABLED': '0',
            'TMPDIR': tempfile.gettempdir(),
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'memories.sqlite3',
                           namespace='configuration-test', workspace='synthetic')
        # Initialize existing research tables before taking unchanged-state snapshots.
        ResearchLayer(self.store)
        for content in ('Casey relay configuration fixture.', 'Casey relay offline configuration evidence.'):
            row = self.store.remember(content, 'synthetic')
            # Positive fixtures need explicit confirmation, not implicit legacy
            # eligibility. Keep every fallback/no-network assertion below.
            repair = self.store.provenance_repair(row['id'], user_confirmed=True)
            self.assertTrue(repair['repair_applied'])
            self.assertEqual(repair['classification'], 'verified')
        self.remote = {
            'PALIMPSEST_EMBEDDING_ENABLED': '1',
            'REMOTE_GPU_EMBEDDING_URL': 'http://gpu.example.test:8000/v1',
            'REMOTE_GPU_EMBEDDING_MODEL': 'fixture-model',
            'REMOTE_GPU_EMBEDDING_ALLOW_REMOTE': '1',
            'PALIMPSEST_VECTOR_DB': str(Path(self.tmp.name) / 'must-not-exist.sqlite3'),
        }
        self.guards = {}
        for target in ('palimpsest.embedding_provider.urlopen',
                       'palimpsest.vector_adapters.urlopen',
                       'socket.create_connection',
                       'palimpsest.research.ResearchLayer.embed_current_memories'):
            guard = patch(target, side_effect=AssertionError('unexpected transport/backfill'))
            self.guards[target] = guard.start()
            self.addCleanup(guard.stop)
        self.addCleanup(self.assert_no_transport_or_backfill)

    def assert_no_transport_or_backfill(self):
        for guard in self.guards.values():
            guard.assert_not_called()

    def snapshot(self):
        with self.store._connection() as db:
            return tuple(db.iterdump())

    def assert_safe_fallback(self, layer, before):
        self.assertIsNone(layer.vector_provider)
        self.assertIsNone(layer.vector_store)
        expected = self.store.search('Casey relay', limit=5, resolve=False)
        self.assertEqual(len(expected), 2)
        rows = layer.configured_hybrid_search('Casey relay', limit=5)
        self.assertEqual([r['id'] for r in rows], [r['id'] for r in expected])
        self.assertTrue(all(r['retrieval_method'] == 'deterministic-fallback' for r in rows))
        hashed = layer.embedding_search('Casey relay', limit=5)
        self.assertEqual({r['id'] for r in hashed}, {r['id'] for r in expected})
        self.assertTrue(all(r['retrieval_method'] in {
            'deterministic-fallback', 'deterministic+hash-rerank'} for r in hashed))
        self.assertEqual(layer.embedding_search('Casey relay', limit=5), hashed)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(Path(self.remote['PALIMPSEST_VECTOR_DB']).exists())
        self.assertFalse(Path(self.store._path + '.vectors.sqlite3').exists())

    def test_disabled_switch_wins_over_explicit_remote_configuration(self):
        for disabled in ('0', 'false', 'no', 'FALSE', 'NO'):
            with self.subTest(disabled=disabled), patch.dict(os.environ, {
                    **self.remote, 'PALIMPSEST_EMBEDDING_ENABLED': disabled}), \
                    patch.object(RemoteGPUEmbeddingProvider, 'from_environment') as factory, \
                    patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
                before = self.snapshot()
                self.assert_safe_fallback(ResearchLayer(self.store), before)
                factory.assert_not_called()
                backend.assert_not_called()

    def test_enabled_remote_configuration_uses_only_explicit_fake_dependencies(self):
        provider = Mock(base_url=self.remote['REMOTE_GPU_EMBEDDING_URL'])
        with patch.dict(os.environ, self.remote), \
                patch.object(RemoteGPUEmbeddingProvider, 'from_environment', return_value=provider) as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
            before = self.snapshot()
            layer = ResearchLayer(self.store)
            self.assertIs(layer.vector_provider, provider)
            self.assertIs(layer.vector_store, backend.return_value)
            factory.assert_called_once_with()
            backend.assert_called_once_with(self.remote['PALIMPSEST_VECTOR_DB'])
            provider.embed.assert_not_called()
            self.assertEqual(backend.return_value.mock_calls, [])
            self.assertEqual(self.snapshot(), before)
            self.assertFalse(Path(self.remote['PALIMPSEST_VECTOR_DB']).exists())

    def test_unset_switch_preserves_existing_default_enabled_behavior(self):
        with patch.dict(os.environ, self.remote), \
                patch.object(RemoteGPUEmbeddingProvider, 'from_environment') as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
            del os.environ['PALIMPSEST_EMBEDDING_ENABLED']
            layer = ResearchLayer(self.store)
            self.assertIs(layer.vector_provider, factory.return_value)
            self.assertIs(layer.vector_store, backend.return_value)
            factory.assert_called_once_with()
            backend.assert_called_once_with(self.remote['PALIMPSEST_VECTOR_DB'])
            factory.return_value.embed.assert_not_called()
            self.assertEqual(backend.return_value.mock_calls, [])

    def test_enabled_without_remote_url_does_not_select_ambient_local_provider(self):
        with patch.dict(os.environ, {
                'PALIMPSEST_EMBEDDING_ENABLED': '1',
                'LM_STUDIO_EMBEDDING_URL': 'http://127.0.0.1:1234/v1',
                'LM_STUDIO_EMBEDDING_MODEL': 'not-selected'}), \
                patch.object(RemoteGPUEmbeddingProvider, 'from_environment') as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
            before = self.snapshot()
            self.assert_safe_fallback(ResearchLayer(self.store), before)
            factory.assert_not_called()
            backend.assert_not_called()

    def test_invalid_remote_configuration_falls_back_without_backend(self):
        invalid = (
            {'REMOTE_GPU_EMBEDDING_URL': 'file:///not-an-endpoint'},
            {'REMOTE_GPU_EMBEDDING_MODEL': ''},
            {'REMOTE_GPU_EMBEDDING_ALLOW_REMOTE': '0'},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides), patch.dict(os.environ, {**self.remote, **overrides}), \
                    patch.object(RemoteGPUEmbeddingProvider, 'from_environment', wraps=RemoteGPUEmbeddingProvider.from_environment) as factory, \
                    patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
                before = self.snapshot()
                self.assert_safe_fallback(ResearchLayer(self.store), before)
                factory.assert_called_once_with()
                backend.assert_not_called()

    def test_unavailable_provider_constructor_falls_back_without_backend(self):
        with patch.dict(os.environ, self.remote), \
                patch.object(RemoteGPUEmbeddingProvider, 'from_environment', side_effect=RuntimeError('fixture unavailable')) as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore') as backend:
            before = self.snapshot()
            self.assert_safe_fallback(ResearchLayer(self.store), before)
            factory.assert_called_once_with()
            backend.assert_not_called()

    def test_unavailable_vector_store_clears_partially_constructed_provider(self):
        provider = Mock()
        with patch.dict(os.environ, self.remote), \
                patch.object(RemoteGPUEmbeddingProvider, 'from_environment', return_value=provider) as factory, \
                patch('palimpsest.vector_store.SQLiteVectorStore', side_effect=OSError('fixture unavailable')) as backend:
            before = self.snapshot()
            self.assert_safe_fallback(ResearchLayer(self.store), before)
            factory.assert_called_once_with()
            backend.assert_called_once_with(self.remote['PALIMPSEST_VECTOR_DB'])
            provider.embed.assert_not_called()


if __name__ == '__main__':
    unittest.main()
