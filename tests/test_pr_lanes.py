"""Exercise impact routing before any dependency or browser setup."""
import unittest
from pathlib import Path

import yaml

from scripts.pr_lanes import ALL, lanes


class LaneTests(unittest.TestCase):
    def test_narrow_changes(self):
        for path, expected in {
            'README.md': {'docs'},
            'palimpsest/domains/cognition/cog_practice.py': {'core'},
            'palimpsest/domains/knowledge/google_source_oauth.py': {'core', 'browser'},
            'palimpsest/domains/vectors/weaviate_vector_backend.py': {'core'},
            'palimpsest/domains/evaluation/contract_benchmark.py': {'core', 'benchmark', 'evaluation'},
            'palimpsest/domains/operations/admin_settings.py': {'core', 'docs', 'browser'},
            'docs/site/api.md': {'docs'},
            'tests/test_originals.py': {'core'},
            'tests/test_opensearch_authority_live.py': {'core', 'live'},
            'ui/src/OverviewDashboard.jsx': {'browser', 'core'},
            'ui/test-cognition-nav.cjs': {'browser'},
            'integrations/codex/plugin/README.md': {'core'},
            'integrations/hermes/plugin/__init__.py': {'core', 'hermes'},
            'integrations/hermes/ui/desktop/plugin.js': {'core', 'hermes', 'browser'},
            'tests/test_hermes_ui_insights_render.py': {'core', 'hermes', 'browser'},
            'palimpsest/domains/opensearch/conflict_resolution.py': {'core', 'live', 'smoke'},
        }.items():
            with self.subTest(path=path):
                self.assertEqual(lanes([path]), expected)
        self.assertEqual(lanes(['README.md', 'tests/test_originals.py']), {'docs', 'core'})

    def test_invalid_or_shared_requires_all(self):
        self.assertEqual(lanes([]), ALL)
        for path in ('pyproject.toml', '.github/workflows/local-ui.yml', 'palimpsest/store.py',
                     'tests/__init__.py', 'palimpsest/domains/storage/schema.py', 'unknown',
                     'palimpsest/domains/operations/service.py', 'requirements-ci.lock'):
            self.assertEqual(lanes(['README.md', path]), ALL)

    def test_pre_setup_gate_and_base_admission(self):
        root = Path(__file__).resolve().parents[1] / '.github/workflows'
        for name, job, lane in [('pull-request', 'benchmark-reproducibility', 'benchmark'),
                                ('pull-request', 'protected-deployment-isolation', 'isolation'),
                                ('pull-request', 'core', 'core'), ('hermes-native', 'hermes-native-acceptance', 'hermes'),
                                ('engine-smoke', 'engine-and-docs', 'smoke'), ('docs', 'docs', 'docs')]:
            steps = yaml.safe_load((root / (name + '.yml')).read_text())['jobs'][job]['steps']
            self.assertIn('scripts/pr_lanes.py', steps[1]['run'])
            self.assertIn(lane, steps[1]['run'])
            for step in steps[2:]:
                if step.get('name') == 'Reject an advanced PR base':
                    self.assertEqual(step['if'], "github.event_name == 'pull_request'")
                else:
                    self.assertIn('steps.impact.outputs.run_', step['if'])
