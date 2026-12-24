"""Contract for the protected-deployment isolation CI acceptance job."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ProtectedDeploymentIsolationCIContract(unittest.TestCase):
    def test_workflow_job_is_ubuntu_latest_positive_acceptance_with_cleanup_trap(self):
        import yaml

        workflow = yaml.safe_load(
            (ROOT / ".github/workflows/pull-request.yml").read_text())
        job = workflow["jobs"]["protected-deployment-isolation"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(
            job["if"],
            "github.event.pull_request.head.repo.full_name == github.repository "
            "|| github.event_name == 'workflow_dispatch'"
            " || (github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v'))")
        steps = job["steps"]
        checkouts = [step for step in steps
                     if str(step.get("uses", "")).startswith("actions/checkout@")]
        self.assertTrue(checkouts)
        self.assertIs(checkouts[0]["with"]["persist-credentials"], False)
        script = "\n".join(str(step.get("run", "")) for step in steps)
        self.assertIn("scripts/protected_deployment_isolation.py --state", script)
        self.assertIn("--cleanup", script)
        self.assertIn("trap cleanup EXIT", script)
        # The job comment/docstring must label the job as proving the layout
        # works, not that a host is configured that way.
        text = (ROOT / ".github/workflows/pull-request.yml").read_text()
        self.assertIn("proves the layout works", text)
        self.assertIn("does not\n    # assert that any host is configured this way", text)

    def test_script_and_negative_local_gate_are_present(self):
        script = (ROOT / "scripts/protected_deployment_isolation.py").read_text()
        for marker in (
                "protected-deployment-isolation",
                "agent_os_isolation",
                "agent_credential_approval_denied",
                "reviewer_exact_approval_searchable",
                "second_approval_no_duplicate",
                "revoked_reviewer_decisions_denied",
                "teardown",
                "wal-file-write", "shm-file-write",
                "database-file-write", "authority-parent-directory-write"):
            self.assertIn(marker, script)
        helper = (ROOT / "scripts/protected_deployment_isolation_helper.py").read_text()
        self.assertIn("protected_review_grants", (ROOT / "palimpsest/domains/storage/security.py").read_text())
        self.assertIn("probe-agent", helper)
        gate = (ROOT / "tests/test_separate_identity_deployment.py").read_text()
        self.assertNotIn("skipTest", gate)
        self.assertNotIn("expectedFailure", gate)
        self.assertIn("with self.assertRaises(AssertionError)", gate)


if __name__ == "__main__":
    unittest.main()
