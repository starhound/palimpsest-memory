"""Require exhaustive tag tests and the specialized acceptance jobs at the same revision."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


class ReleaseFullCoverageTests(unittest.TestCase):
    def test_tagged_release_keeps_complete_serial_core_and_docs(self):
        release = (WORKFLOWS / "release-gates.yml").read_text()
        self.assertIn("unittest discover -s tests -p 'test_*.py' -q", release)
        self.assertIn("node --test integrations/openclaw/tests/*.test.js", release)
        self.assertIn("mkdocs build --strict", release)
        self.assertIn("scripts/check_docs.py", release)
        self.assertIn("scripts/check_release_contract.py", release)
        self.assertNotIn("--workers", release, "tagged core must stay serial")

    def test_live_and_isolated_opensearch_acceptance_remains_required_on_pr(self):
        pr = (WORKFLOWS / "pull-request.yml").read_text()
        for required in (
            "opensearch-authority-live:",
            "PALIMPSEST_REQUIRE_LIVE_OPENSEARCH: '1'",
            "PALIMPSEST_TEST_NATIVE_SERVICE_LIVE: '1'",
            "PALIMPSEST_REQUIRE_ISOLATED_RESTORE: '1'",
            "PALIMPSEST_TEST_OPENSEARCH_CROSS_CLUSTER: '1'",
            "tests.test_opensearch_authority_live",
            "python -m benchmarks.bench_authority_retrieval --live --repeats 5",
            "python -m benchmarks.bench_authority_retrieval_heldout --live --stale-probe",
        ):
            with self.subTest(required=required):
                self.assertIn(required, pr)
        self.assertNotIn("continue-on-error", pr)

    def test_hermes_and_deployment_isolation_acceptance_remain_pr_gates(self):
        hermes = (WORKFLOWS / "hermes-native.yml").read_text()
        pr = (WORKFLOWS / "pull-request.yml").read_text()
        self.assertIn("pull_request:", hermes)
        self.assertIn("scripts/run_hermes_native_acceptance.sh", hermes)
        self.assertIn("ref: a428f5344f777ccafe389c79d5b09384abef1437", hermes)
        self.assertIn("protected-deployment-isolation:", pr)
        self.assertIn("scripts/protected_deployment_isolation.py --state", pr)

    def test_browser_acceptance_remains_a_pr_lane_and_artifact_build_is_main_only(self):
        local_ui = (WORKFLOWS / "local-ui.yml").read_text()
        artifact = (WORKFLOWS / "browser-runtime.yml").read_text()
        self.assertIn("pull_request:", local_ui)
        self.assertIn("npx --no-install playwright install chromium", local_ui)
        self.assertIn("npm test", local_ui)
        self.assertIn("test-settings.cjs", local_ui)
        # This artifact build is intentionally main-only, so it cannot replace
        # the PR browser runtime consumer and browser tests above.
        self.assertIn("branches: [main]", artifact)
        self.assertIn("github.ref == 'refs/heads/main'", artifact)

    def test_fork_prs_do_not_supply_all_required_acceptance_evidence(self):
        # Browser, docs, full core and isolation are intentionally trusted-PR
        # jobs; Hermes native acceptance itself runs on all PRs.
        for name in ("pull-request.yml", "local-ui.yml", "docs.yml"):
            text = (WORKFLOWS / name).read_text()
            with self.subTest(workflow=name):
                self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", text)
        hermes = (WORKFLOWS / "hermes-native.yml").read_text()
        self.assertIn("pull_request:", hermes)

    def test_tag_requires_all_specialized_suites_before_build(self):
        import yaml
        from scripts.check_ci_boundaries import routing_errors
        tag = yaml.safe_load((WORKFLOWS / 'release-gates.yml').read_text())
        expected = {'acceptance': 'pull-request', 'browser-suite': 'local-ui', 'native-suite': 'hermes-native'}
        self.assertEqual(set(tag['jobs']['release']['needs']), set(expected))
        self.assertIn('unittest discover -s evaluation', str(tag['jobs']['release']))
        groups = set()
        for job, name in expected.items():
            path = f'./.github/workflows/{name}.yml'
            self.assertEqual(tag['jobs'][job]['uses'], path)
            workflow = yaml.load((ROOT / path).read_text(), Loader=yaml.BaseLoader)
            self.assertIn('workflow_call', workflow['on'])
            groups.add(workflow['concurrency']['group'])
            for key, config in workflow['jobs'].items():
                if key != 'core' and 'if' in config:
                    self.assertIn("startsWith(github.ref, 'refs/tags/v')", config['if'])
            for change in ('@main', '\n    secrets: inherit', '\n    if: false'):
                self.assertTrue(routing_errors('release-gates.yml', 'jobs:\n  ' + job + ':\n    uses: ' + path + change))
        self.assertEqual(len(groups), len(expected))
