import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app


class NativeTypoMcpTests(unittest.TestCase):
    def app(self, enabled):
        backend = SimpleNamespace(index='fixture-index', dimension=2)
        store = Mock()
        store.namespace = 'fixture'
        store.workspace = 'synthetic'
        store.backend = backend
        store.scope = {'namespace': 'fixture', 'workspace': 'synthetic'}
        store.search.return_value = []
        store.verify.return_value = None
        store._search_typo_current.return_value = [{'id': 'synthetic', 'retrieval_method': 'bounded-typo-fallback'}]
        credentials = AuthorityCredentials('r' * 40, 'w' * 40, 'synthetic')
        app = create_authority_app(store, credentials, enable_native_typo_recall=enabled)
        app.state.fixture_store = store
        app.state.fixture_credentials = credentials
        app.state.fixture_service = next(m.kwargs['service'] for m in app.user_middleware
                                         if m.cls.__name__ == 'RegistryAuthMiddleware')
        return app

    def tools(self, app):
        return asyncio.run(app.state.authority_mcp_server.list_tools())

    def test_native_typo_is_not_discovered_by_default(self):
        app = self.app(False)
        tool = next(t for t in self.tools(app) if t.name == 'memory_search_hybrid')
        self.assertNotIn('typo_policy', tool.inputSchema['properties'])

    def test_explicit_flag_discovers_native_typo_policy(self):
        app = self.app(True)
        tool = next(t for t in self.tools(app) if t.name == 'memory_search_hybrid')
        self.assertIn('typo_policy', tool.inputSchema['properties'])

    def test_invalid_raw_policy_refuses_before_tool_or_backend(self):
        app = self.app(True)
        server = app.state.authority_mcp_server
        with self.assertRaises(Exception):
            asyncio.run(server.call_tool('memory_search_hybrid', {
                'query': 'cedar bakcup', 'typo_policy': '{"terms":["bakcup"]}'
            }))
        app.state.fixture_store._search_typo_current.assert_not_called()
        app.state.fixture_store.search.assert_not_called()

    def test_sql_budget_and_temporal_or_relationship_combinations_refuse(self):
        app = self.app(True)
        server = app.state.authority_mcp_server
        cases = (
            {'query': 'cedar bakcup', 'typo_policy': {'terms': ['bakcup'], 'max_sql_steps': 100}},
            {'query': 'cedar bakcup', 'as_of': '2026-01-01T00:00:00Z',
             'typo_policy': {'terms': ['bakcup']}},
            {'query': 'cedar bakcup', 'relationship_policy': {},
             'typo_policy': {'terms': ['bakcup']}},
        )
        for args in cases:
            with self.subTest(args=args), self.assertRaises(Exception):
                asyncio.run(server.call_tool('memory_search_hybrid', args))
        app.state.fixture_store._search_typo_current.assert_not_called()
        app.state.fixture_store.search.assert_not_called()

    def test_opt_in_native_call_and_legacy_default_call_are_separate(self):
        from adapters.palimpsest_mcp_http import _request_authorization
        app = self.app(True)
        marker = _request_authorization.set((app.state.fixture_service, 'w' * 40))
        try:
            tool = app.state.authority_mcp_server._tool_manager._tools['memory_search_hybrid']
            response = asyncio.run(tool.fn('cedar bakcup', 5, False, None, None, None,
                                           {'terms': ['bakcup']}))
        finally:
            _request_authorization.reset(marker)
        self.assertEqual(response['results'][0]['retrieval_method'], 'bounded-typo-fallback')
        app.state.fixture_store._search_typo_current.assert_called_once_with(
            'cedar bakcup', {'terms': ['bakcup']}, limit=5, prefetch=False)
        app.state.fixture_store.search.assert_not_called()

        legacy = self.app(False)
        marker = _request_authorization.set((legacy.state.fixture_service, 'w' * 40))
        try:
            legacy_tool = legacy.state.authority_mcp_server._tool_manager._tools['memory_search_hybrid']
            asyncio.run(legacy_tool.fn('cedar backup', 5, False, None, None, None))
        finally:
            _request_authorization.reset(marker)
        legacy.state.fixture_store.search.assert_called_once()
        legacy.state.fixture_store._search_typo_current.assert_not_called()

    def test_native_failure_does_not_fall_back_to_legacy_search(self):
        from adapters.palimpsest_mcp_http import _request_authorization
        app = self.app(True)
        app.state.fixture_store._search_typo_current.side_effect = ValueError('synthetic native refusal')
        marker = _request_authorization.set((app.state.fixture_service, 'w' * 40))
        try:
            tool = app.state.authority_mcp_server._tool_manager._tools['memory_search_hybrid']
            with self.assertRaises(Exception):
                asyncio.run(tool.fn('cedar bakcup', 5, False, None, None, None,
                                    {'terms': ['bakcup']}))
        finally:
            _request_authorization.reset(marker)
        app.state.fixture_store.search.assert_not_called()
