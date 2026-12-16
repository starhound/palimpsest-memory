import unittest
from pathlib import Path
from palimpsest.code_index import CodeIndex
class DashboardAssetIndexTests(unittest.TestCase):
    def test_generated_bundle_is_not_source_index_input(self):
        root=Path(__file__).resolve().parents[1]
        tracked=CodeIndex.__new__(CodeIndex)._tracked(str(root))
        # cognition.js is maintained directly, not emitted by the React build.
        self.assertEqual(
            {p for p in tracked if p.startswith('adapters/local_ui_assets/') and p.endswith(('.js','.css'))},
            {'adapters/local_ui_assets/cognition.js'},
            'index authored cognition source, but exclude generated dashboard bundles',
        )
        self.assertIn('ui/src/App.jsx',tracked)
