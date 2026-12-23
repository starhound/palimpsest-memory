import unittest

from adapters.authority_viewer import AuthorityBackend, require_workspace_owner
from adapters.local_ui_inventory import Inventory


class AuthorityViewerTests(unittest.TestCase):
    def test_public_workspace_requires_exactly_one_subject(self):
        require_workspace_owner({'allowed_subjects': ['owner']})
        for subjects in ([], ['owner', 'other']):
            with self.assertRaises(ValueError):
                require_workspace_owner({'allowed_subjects': subjects})

    def test_sidecar_is_operator_selected_and_does_not_enable_writes(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from palimpsest.cognition import Authority

        source = Authority('http://127.0.0.1:9876/mcp', 'demo', 'demo', 'a' * 64, exact_bridge=True)
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ', {'PALIMPSEST_COGNITION': '1'}):
            root = Path(tmp) / 'working-set'
            backend = AuthorityBackend(self.fail, source=source, read_set=root)
            bridge = backend._cognition_bridge
            self.assertIsNone(AuthorityBackend(self.fail)._cognition_bridge.directory)
            self.assertEqual(bridge.directory, root)
            status = backend.scoped_cognition('owner', 'status', {}, lambda: True)
            self.assertTrue(status['can_preview'])
            self.assertFalse(status.get('can_bind'))
            handle = bridge._remember('owner', {})
            for action in ('bind', 'model.plan', 'model.rebuild'):
                reply = backend.scoped_cognition('owner', action, {'handle': handle}, lambda: True)
                self.assertEqual(reply, {'status': 'selection_unavailable'})
            self.assertFalse(root.exists())

    def setUp(self):
        self.calls = []

        def call(tool, args):
            self.calls.append((tool, args))
            if tool == 'memory_browse':
                return {'results': [{'id': 'row', 'status': 'active', 'content': 'VM memory'}], 'next_offset': None}
            if tool == 'memory_health':
                return {'status': 'ok', 'memory_backend': 'opensearch', 'authoritative': True,
                        'namespace': 'test', 'workspace': 'test'}
            if tool == 'memory_search_hybrid':
                return {'results': []}
            raise AssertionError(tool)

        self.backend = AuthorityBackend(call)

    def test_overview_uses_authoritative_inventory(self):
        overview = Inventory(self.backend).overview()
        self.assertEqual(overview['inventory']['total_active'], 1)
        self.assertEqual(overview['backend']['configured_memory_backend'], 'opensearch')

    def test_manual_search_does_not_inflate_automatic_recall(self):
        self.backend.read('search_hybrid', {'query': 'test', 'limit': 20, 'prefetch': True})
        self.assertEqual(self.calls, [('memory_search_hybrid', {'query': 'test', 'limit': 20, 'prefetch': False})])

    def test_write_not_forwarded(self):
        with self.assertRaises(ValueError):
            self.backend.read('memory_forget', {'id': 'row'})
        self.assertEqual(self.calls, [])
