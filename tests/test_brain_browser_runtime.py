"""Portable graph-browser acceptance prerequisites; actual browser is npm test."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BrainBrowserRuntimeTests(unittest.TestCase):
    def test_browser_fixture_uses_portable_python_with_explicit_override(self):
        source = (ROOT / "ui/test-brain-inspector.cjs").read_text()
        self.assertIn("process.env.PALIMPSEST_TEST_PYTHON||'python'", source)
        self.assertNotIn("/home/example/", source)

    def test_browser_workflow_installs_core_before_public_path_acceptance(self):
        workflow = (ROOT / ".github/workflows/local-ui.yml").read_text()
        install = "python scripts/install_ci_dependencies.py --extras ui-sso,documents --cache-result \"miss\""
        self.assertEqual(workflow.count(install), 1)
        self.assertLess(
            workflow.index(install),
            workflow.index("- run: npm test"),
        )
