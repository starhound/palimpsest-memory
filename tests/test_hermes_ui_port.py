"""Portable upstream contracts for the Hermes UI integration boundary."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "integrations" / "hermes" / "ui"


class HermesUIPortTests(unittest.TestCase):
    def test_dashboard_manifest_points_at_checked_in_ui_assets(self):
        manifest = json.loads((UI / "dashboard/manifest.json").read_text())
        self.assertEqual(manifest["entry"], "dist/library-v4.js")
        self.assertEqual(manifest["css"], "dist/library-v3.css")
        self.assertEqual(manifest["api"], "plugin_api.py")
        for relative in (manifest["entry"], manifest["css"], manifest["api"]):
            self.assertTrue((UI / "dashboard" / relative).is_file(), relative)

    def test_bridge_has_only_read_routes_and_bounded_search_validation(self):
        bridge = (UI / "dashboard/plugin_api.py").read_text()
        routes = set(re.findall(r'@router\.(get|post)\("([^\"]+)"', bridge))
        self.assertEqual(routes, {
            ("get", "/library"), ("post", "/search"), ("get", "/health"),
            ("post", "/cognition/preview"), ("get", "/cognition/status"), ("get", "/inspect"), ("get", "/usage"), ("get", "/view"),
        })
        self.assertIn("load_authority_settings(home)", bridge)
        self.assertIn("build_authority_client(settings)", bridge)
        self.assertIn("set(body) != {\"query\"}", bridge)
        self.assertIn("len(query) > _MAX_QUERY", bridge)
        self.assertIn("Cache-Control", bridge)

    def test_ui_assets_contain_no_fixed_endpoint_or_profile_paths(self):
        paths = [UI / "dashboard/plugin_api.py", UI / "dashboard/dist/library-v4.js",
                 UI / "desktop/plugin.js"]
        combined = "\n".join(path.read_text() for path in paths)
        forbidden = re.compile(r"https?://|(?:localhost|127\.0\.0\.1)|/home/[\w.-]+|\b15\d{3}\b")
        self.assertIsNone(forbidden.search(combined))
        bundle = (UI / "dashboard/dist/library-v4.js").read_text()
        self.assertIn("${api}/health", bundle)
        self.assertIn("${api}/cognition/status", bundle)


if __name__ == "__main__":
    unittest.main()
