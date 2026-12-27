"""Rendered interaction test for the Hermes dashboard memory insights bundle.

Real React (19) and headless Chrome drive the committed bundle against a stand-in
for the dashboard SDK (``window.__HERMES_PLUGIN_SDK__`` with ``React`` and
``fetchJSON``; plugins register with ``window.__HERMES_PLUGINS__.register``).
All data is synthetic. The test is skipped, never faked, when React, Playwright's
driver or Chrome is not installed; point ``PALIMPSEST_UI_TEST_NODE_MODULES``,
``PALIMPSEST_UI_TEST_PLAYWRIGHT`` and ``PALIMPSEST_UI_TEST_CHROME`` at them.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "integrations" / "hermes" / "ui" / "dashboard" / "dist" / "library-v4.js"
HARNESS = Path(__file__).with_name("hermes_ui_render_harness.cjs")
MODULES = ROOT / "ui" / "node_modules"


def _first(*candidates):
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def _tools():
    react = _first(os.environ.get("PALIMPSEST_UI_TEST_NODE_MODULES"),
                   MODULES)
    playwright = _first(os.environ.get("PALIMPSEST_UI_TEST_PLAYWRIGHT"),
                        MODULES / "playwright-core")
    chrome = _first(os.environ.get("PALIMPSEST_UI_TEST_CHROME"), shutil.which("google-chrome"),
                    shutil.which("google-chrome-stable"))
    return react, playwright, chrome, shutil.which("node")


@unittest.skipUnless(all(_tools()), "React, playwright-core, Chrome and node are required for the rendered test")
class RenderedInsightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        react, playwright, chrome, node = _tools()
        env = {**os.environ, "REACT_ROOT": react, "PLAYWRIGHT_CORE": playwright, "CHROME": chrome, "BUNDLE": str(BUNDLE),
               "DESKTOP": str(BUNDLE.parents[2] / "desktop" / "plugin.js")}
        done = subprocess.run([node, str(HARNESS)], env=env, capture_output=True, text=True, timeout=240)
        if done.returncode:
            raise AssertionError(f"render harness failed: {done.stderr[-2000:]}")
        cls.out = json.loads(done.stdout)

    def test_explicit_preview_shows_digest_and_discards_denied_or_late_results(self):
        for name in ('browse', 'desktop_browse'):
            with self.subTest(surface=name):
                self._assert_preview(self.out[name])

    def _assert_preview(self, run):
        self.assertEqual(run['preview']['calls'][-1], 'POST /cognition/preview')
        self.assertIn('ab' * 16 + ' · revision ' + 'cd' * 32, run['preview']['body'])
        self.assertIn('Preview unavailable', run['denial']['body'])
        self.assertIn('No references were retained', run['denial']['body'])
        self.assertIn('hermes palimpsest cognition grant-preview --confirm', run['denial']['body'])
        self.assertIn('This grants preview only', run['denial']['body'])
        self.assertIn('provider, user_id and org_id', run['denial']['body'])
        self.assertIn('identity JSON on stdin', run['denial']['body'])
        self.assertNotIn('grant-chat', run['denial']['body'])
        self.assertNotIn('paper', run['denial']['body'])
        self.assertNotIn('private details', run['denial']['body'])
        self.assertEqual(run['unmounted'], '')
        for state in ('late', 'reload', 'lateError'):
            self.assertNotIn('Preview unavailable', run[state]['body'])
        for state in ('denial', 'late', 'reload', 'lateError'):
            self.assertNotIn('ab' * 16, run[state]['body'])
            self.assertNotIn('private details', run[state]['body'])

    def test_no_page_errors_in_any_scenario(self):
        for name, result in self.out.items():
            self.assertEqual(result["errors"], [], name)

    def test_browse_shows_scoped_freshness_and_no_fetch_per_row(self):
        run = self.out["browse"]
        first = run["initial"]
        self.assertEqual(first["rowCount"], 20)
        self.assertEqual(first["state"], "ok")
        self.assertEqual(sorted(first["calls"]), ["GET /cognition/status", "GET /health", "GET /library?offset=0", "GET /usage"])
        self.assertEqual(first["badge"], "Authority available")
        self.assertIn("newest memory shown was updated 2026-12-09 UTC", first["freshness"])
        self.assertEqual(len(first["nextSteps"]), 1)
        self.assertIn("Review the next page", first["nextSteps"][0])
        self.assertIn("Source hermes-native · Revision 1 ·", first["body"])
        # One explicit click on one row costs exactly one authority read, not 20.
        after = run["afterFirstInspect"]["calls"]
        self.assertEqual(len(after) - len(first["calls"]), 1)
        self.assertEqual(after[-1], f"GET /inspect?id={'12' * 16}")
        text = run["afterFirstInspect"]["revisions"]
        self.assertIn("2 earlier revisions before revision 3", text)
        self.assertIn("Revision 1 · updated 2026-12-01 UTC", text)
        self.assertIn("Revision 2 · updated 2026-12-02 UTC", text)
        self.assertIn("Conflict resolved", text)

    def test_search_explains_only_returned_signals_and_inspects_top_result(self):
        run = self.out["search"]
        found = run["afterSearch"]
        self.assertEqual(found["state"], "ok")
        self.assertIn("Searched this profile’s active scope for “tea” using synthetic-method-v1 · status supported.", found["searched"])
        self.assertEqual(found["why"], ["Matched on: keyword match, rank 1; meaning match, rank 2; vector similarity 0.500; "
                                        "structure similarity 0.250; entity overlap 1.000 (tea)."])
        self.assertIn("Source evidence: current, unreviewed.", found["body"])
        self.assertEqual(len(found["nextSteps"]), 1)
        self.assertIn("Inspect top result", found["nextSteps"][0])
        searches = [c for c in found["calls"] if c.startswith("POST /search")]
        self.assertEqual(searches, ["POST /search"])
        self.assertEqual(run["afterInspectTop"]["calls"][-1], f"GET /inspect?id={'10' * 16}")
        self.assertIn("Revision 2 · updated 2026-12-02 UTC", run["afterInspectTop"]["revisions"])

    def test_empty_search_is_distinct_from_unavailable_and_offers_one_step(self):
        run = self.out["search_empty"]
        empty = run["afterSearch"]
        self.assertEqual(empty["state"], "empty")
        self.assertIn("search completed and returned no supported matches (no eligible evidence)", empty["status"])
        self.assertEqual(len(empty["nextSteps"]), 1)
        self.assertIn("Browse all", empty["nextSteps"][0])
        self.assertEqual(empty["rowCount"], 0)
        self.assertEqual(run["afterBrowse"]["state"], "ok")
        self.assertIn("GET /library?offset=0", run["afterBrowse"]["calls"][-1])

    def test_empty_library_is_not_unavailable(self):
        view = self.out["library_empty"]["initial"]
        self.assertEqual(view["state"], "empty")
        self.assertIn("this scope has no active memories", view["status"])
        self.assertIn("Save a memory with the Hermes memory tool", view["nextSteps"][0])
        self.assertNotIn("Retry", view["nextSteps"][0])

    def test_unavailable_then_retry_recovers(self):
        run = self.out["unavailable"]
        self.assertEqual(run["initial"]["state"], "unavailable")
        self.assertIn("This is not an empty library", run["initial"]["status"])
        self.assertIn("Retry", run["initial"]["nextSteps"][0])
        self.assertEqual(run["afterRetry"]["state"], "ok")
        self.assertEqual(run["afterRetry"]["rowCount"], 2)

    def test_partial_states_name_what_is_missing(self):
        both = self.out["partial"]["initial"]
        self.assertEqual(both["state"], "partial")
        self.assertIn("backend health, usage counters", both["status"])
        self.assertEqual(both["badge"], "Authority unavailable")
        search = self.out["partial_search"]["afterSearch"]
        self.assertEqual(search["state"], "partial")
        self.assertIn("retrieval status “insufficient_evidence”", search["status"])
        self.assertIn("source evidence was truncated", search["status"])
        self.assertEqual(len(search["nextSteps"]), 1)

    def test_desktop_registers_the_sdk_contract_and_matches_the_insight_behaviour(self):
        browse = self.out["desktop_browse"]
        self.assertEqual(browse["registered"], [{"id": "page", "area": "routes", "path": "/palimpsest"},
                                                {"id": "nav", "area": "nav", "path": "/palimpsest"}])
        self.assertEqual(browse["initial"]["calls"], ["GET /library?offset=0", "GET /cognition/status"])
        self.assertEqual(browse["initial"]["state"], "ok")
        self.assertIn("newest memory shown was updated 2026-12-09 UTC", browse["initial"]["freshness"])
        self.assertEqual(len(browse["initial"]["nextSteps"]), 1)
        self.assertEqual(len(browse["afterFirstInspect"]["calls"]) - len(browse["initial"]["calls"]), 1)
        self.assertIn("Revision 2 · updated 2026-12-02 UTC", browse["afterFirstInspect"]["revisions"])
        found = self.out["desktop_search"]["afterSearch"]
        self.assertIn("using synthetic-method-v1 · status supported", found["searched"])
        self.assertIn("keyword match, rank 1", found["why"][0])
        self.assertIn("Source evidence: current, unreviewed.", found["body"])
        self.assertEqual(self.out["desktop_search_empty"]["afterSearch"]["state"], "empty")
        self.assertEqual(self.out["desktop_unavailable"]["initial"]["state"], "unavailable")
        self.assertEqual(self.out["desktop_unavailable"]["afterRetry"]["state"], "ok")
        self.assertEqual(self.out["desktop_partial_search"]["afterSearch"]["state"], "partial")

    def test_dynamic_memory_content_is_rendered_as_text_on_both_surfaces(self):
        for name in ("xss", "desktop_xss"):
            with self.subTest(name=name):
                body = self.out[name]["initial"]["body"]
                self.assertIn("<img src=x onerror=window.__pwned=1>", body)
                self.assertEqual(self.out[name]["initial"]["images"], 0)

    def test_rendered_pages_never_contain_withheld_vocabulary(self):
        for name, result in self.out.items():
            for key in ("initial", "final"):
                body = result[key]["body"]
                for forbidden in ("conflict_group", "conflict_events", "correction_history", "SENTINEL"):
                    self.assertNotIn(forbidden, body, f"{name}/{key}")


if __name__ == "__main__":
    unittest.main()
