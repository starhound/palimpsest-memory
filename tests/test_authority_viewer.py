import unittest

from adapters.authority_viewer import AuthorityBackend, require_workspace_owner
from adapters.local_ui_inventory import Inventory


class AuthorityViewerTests(unittest.TestCase):
    def test_public_workspace_requires_exactly_one_subject(self):
        require_workspace_owner({'allowed_subjects': ['owner']})
        for subjects in ([], ['owner', 'other']):
            with self.assertRaises(ValueError):
                require_workspace_owner({'allowed_subjects': subjects})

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
