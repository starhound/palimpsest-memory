"""The local browser job skips only confidently docs-only pull requests."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BrowserScopeWorkflowTests(unittest.TestCase):
    def test_browser_scope_is_conservative_and_precedes_setup(self):
        text = (ROOT / ".github/workflows/local-ui.yml").read_text()
        self.assertIn("fetch-depth: 2", text)
        self.assertIn("cancel-in-progress: true", text)
        self.assertIn("github.event.pull_request.number || github.run_id", text)
        self.assertIn("git diff --no-renames --name-only -z", text)
        self.assertIn('"$PR_BASE_SHA" "$GITHUB_SHA"', text)
        self.assertIn("README.md|docs/*.md", text)
        self.assertIn("run_browser=true", text)
        self.assertIn("run_browser=false", text)
        self.assertIn("if: steps.browser_scope.outputs.run_browser != 'false'", text)
        self.assertLess(text.index("name: Check whether the PR changes browser inputs"),
                        text.index("name: Prepare rootless browser runtime"))

    def test_browser_protection_and_manual_dispatch_are_preserved(self):
        text = (ROOT / ".github/workflows/local-ui.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertIn("persist-credentials: false", text)
        self.assertIn("contents: read", text)
        self.assertIn("actions: read", text)
        self.assertIn("attestations: read", text)
        self.assertIn("npx --no-install playwright install chromium", text)
        self.assertIn("npm test", text)
        self.assertIn("test-settings.cjs", text)
        self.assertNotIn("--with-deps", text)

    def test_every_expensive_browser_step_is_scope_guarded(self):
        text = (ROOT / ".github/workflows/local-ui.yml").read_text()
        condition = "if: steps.browser_scope.outputs.run_browser != 'false'"
        self.assertEqual(text.count(condition), 9)
        for command in (
            "Prepare rootless browser runtime", "npm ci --ignore-scripts",
            "npx --no-install playwright install chromium",
            "node ui/test-browser-runtime-font.cjs",
            "Install the local UI prerequisites", "npm test", "node test-settings.cjs",
            "actions/setup-node@", "actions/setup-python@",
        ):
            with self.subTest(step=command):
                index = text.index(command)
                step_start = text.rfind("      - ", 0, index)
                step_end = text.find("\n      - ", index)
                if step_end == -1:
                    step_end = len(text)
                self.assertIn(condition, text[step_start:step_end])
