"""Tagged builds must not acquire privileges in the Kubernetes test pool."""
import unittest

from scripts.check_ci_boundaries import ROOT, main, routing_errors


class ReleaseRunnerBoundaryTests(unittest.TestCase):
    def test_windows_only_for_installer_smoke(self):
        build = self.job('windows-2025', 'python tests/test_windows_installer.py')
        smoke = build.replace('build:', 'smoke:')
        self.assertEqual(routing_errors('windows-installer.yml', smoke), [])
        self.assertTrue(routing_errors('release-gates.yml', smoke))
        self.assertTrue(routing_errors('windows-installer.yml', build))

    def job(self, runner, command):
        return f"jobs:\n  build:\n    runs-on: {runner}\n    steps:\n      - run: {command}\n"

    def test_current_workflows_have_explicit_compatible_boundaries(self):
        main()
        release = (ROOT / '.github/workflows/release-gates.yml').read_text()
        self.assertIn('docker compose build', release)
        self.assertIn('Run the full test suite', release)
        self.assertIn('scripts/index_self.py', release)

    def test_tagged_build_cannot_be_routed_to_restricted_pool(self):
        text = self.job("${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}", 'docker compose build')
        errors = routing_errors('release-gates.yml', text)
        self.assertTrue(any('privilege requested' in error for error in errors))
        self.assertTrue(any('separate compatible' in error for error in errors))

    def test_pool_rejects_privileged_work_and_socket_jobs(self):
        for command in ('sudo apt install a', 'docker build .', 'podman run a',
                        'test -S /var/run/docker.sock'):
            with self.subTest(command=command):
                self.assertTrue(routing_errors('test.yml', self.job("${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}", command)))
        self.assertEqual(routing_errors('test.yml', self.job("${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}", 'python -m unittest')), [])
        for extra in ('    container: image\n', '    services:\n', '    privileged: true\n'):
            self.assertTrue(routing_errors('test.yml', self.job("${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}", 'true') + extra))

    def test_missing_dynamic_or_unrecognized_runner_requires_review(self):
        for runner in ('', '${{ matrix.runner }}', '[self-hosted, linux]', 'other-host'):
            with self.subTest(runner=runner):
                self.assertTrue(routing_errors('test.yml', self.job(runner, 'true')))

    def test_other_hosted_jobs_do_not_exempt_a_restricted_job(self):
        text = self.job('ubuntu-latest', 'docker compose build')
        text += "  tests:\n    runs-on: ${{ vars.PALIMPSEST_CI_RUNNER || 'ubuntu-24.04' }}\n    steps:\n      - run: sudo true\n"
        self.assertTrue(any('/tests:' in error for error in routing_errors('test.yml', text)))
