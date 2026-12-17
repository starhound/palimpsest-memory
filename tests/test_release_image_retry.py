"""Exercise the release workflow's actual image-build shell."""
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ImageRetryTests(unittest.TestCase):
    def run_build(self, mode):
        workflow = (ROOT / '.github/workflows/release-gates.yml').read_text()
        block = workflow.split('      - name: Build the release image\n', 1)[1].split('\n      - name:', 1)[0]
        script = textwrap.dedent(block.split('        run: |\n', 1)[1])
        script = script.split('cd "$context"\n', 1)[1].split('image=$(docker compose config --images)', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / 'fixture'
            fixture.write_text(textwrap.dedent('''\
                docker() {
                  echo attempt >> "$COUNT"
                  local n; n=$(wc -l < "$COUNT")
                  if [[ "$MODE" == transient && "$n" -gt 1 ]]; then return 0; fi
                  if [[ "$MODE" == unrelated ]]; then echo 'Dockerfile syntax error' >&2; return 42; fi
                  if [[ "$MODE" == unauthorized ]]; then echo 'https://auth.docker.io/token?scope=repo429: 401 Unauthorized' >&2; return 44; fi
                  if [[ "$MODE" == unrelated429 ]]; then echo 'other registry: 429 Too Many Requests' >&2; return 43; fi
                  echo 'failed to solve: failed to fetch oauth token: unexpected status from GET request to https://auth.docker.io/token?scope=repository%3Alibrary%2Fpython%3Apull&service=registry.docker.io: 429 Too Many Requests: too many failed login attempts for username or IP address' >&2
                  return 23
                }
                sleep() { echo "$1" >> "$SLEEPS"; }
            '''))
            env = dict(os.environ, BASH_ENV=str(fixture), MODE=mode,
                       COUNT=str(root / 'count'), SLEEPS=str(root / 'sleeps'), LOG=str(root / 'log'))
            result = subprocess.run(['bash', '-eo', 'pipefail', '-c', 'build_log="$LOG"\n' + script], cwd=root,
                                    env=env, text=True, capture_output=True)
            attempts = (root / 'count').read_text().splitlines() if (root / 'count').exists() else []
            sleeps = (root / 'sleeps').read_text().splitlines() if (root / 'sleeps').exists() else []
            return result, len(attempts), sleeps

    def test_transient_docker_hub_429_recovers(self):
        result, attempts, sleeps = self.run_build('transient')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, ['15'])

    def test_persistent_429_fails_bounded(self):
        result, attempts, sleeps = self.run_build('persistent')
        self.assertEqual(result.returncode, 23)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, ['15', '30'])

    def test_unrelated_failures_are_not_retried(self):
        for mode, status in [('unrelated', 42), ('unrelated429', 43), ('unauthorized', 44)]:
            with self.subTest(mode=mode):
                result, attempts, sleeps = self.run_build(mode)
                self.assertEqual(result.returncode, status)
                self.assertEqual(attempts, 1)
                self.assertEqual(sleeps, [])


if __name__ == '__main__':
    unittest.main()
