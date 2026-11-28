import unittest
from pathlib import Path
from palimpsest.code_index import CodeIndex
class DashboardAssetIndexTests(unittest.TestCase):
    def test_generated_bundle_is_not_source_index_input(self):
        root=Path(__file__).resolve().parents[1]
        tracked=CodeIndex.__new__(CodeIndex)._tracked(str(root))
        self.assertFalse([p for p in tracked if p.startswith('adapters/local_ui_assets/') and p.endswith(('.js','.css'))], 'generated React bundle must use existing generated-file exclusion')
        self.assertIn('ui/src/App.jsx',tracked)
