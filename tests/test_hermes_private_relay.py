"""The additive Hermes patch that carries a verified dashboard login across the gateway relay.

Always runs: patch hygiene (declared files, nothing identifying, no credential names in a log call).
Runs when ``PALIMPSEST_HERMES_RELAY_SOURCE`` names a Hermes Git checkout (it is only read, via ``git
archive`` at ``HERMES_BASE`` into a private temporary directory) and ``PALIMPSEST_PRIVATE_TURN_BASE_PATCH``
names the base private-turn patch: base then relay patch are applied in order, and
``tests/hermes_relay_acceptance.py`` is run there with ``PALIMPSEST_HERMES_RELAY_PYTHON`` (default: this
interpreter, which must carry Hermes' own dependencies). Without them the acceptance case reports a skip.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACCEPTANCE = ROOT / "tests" / "hermes_relay_acceptance.py"
sys.path.insert(0, str(ROOT))
from integrations.hermes import admission  # noqa: E402

DECLARED = set(admission.RELAY_PATHS)
SOURCE = os.environ.get("PALIMPSEST_HERMES_RELAY_SOURCE")
SELECTED = [prefix for prefix in os.environ.get("PALIMPSEST_ADMISSION_REVISIONS", "").split(",") if prefix]


def _git(*args, cwd, input=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, input=input)


class PatchHygiene(unittest.TestCase):
    def texts(self):
        for revision in admission.REVISIONS.values():
            yield revision, revision.relay_patch.read_text(encoding="utf-8")

    def test_touches_exactly_the_declared_host_files_and_none_of_the_base_patch_tests(self):
        for revision, text in self.texts():
            with self.subTest(revision=revision.commit[:8]):
                names = set(re.findall(r"^diff --git a/(\S+) b/", text, re.M))
                self.assertEqual(names, DECLARED)
                self.assertNotRegex(text, r"(?i)palimpsest|/home/|\bBearer\b")

    def test_is_additive_to_the_base_patch(self):
        base_only = {"agent/private_turn_admission.py", "agent/inline_tool_executors.py", "agent/tool_executor.py",
                     "tui_gateway/prompt_turn.py"}
        for revision, text in self.texts():
            with self.subTest(revision=revision.commit[:8]):
                names = set(re.findall(r"^diff --git a/(\S+) b/", text, re.M))
                self.assertFalse(names & base_only)  # only the admission module the base created is amended

    def test_the_relay_patch_never_touches_the_per_turn_binding(self):
        """The late-tool-thread fix lives in the base's ``agent/private_turn_admission.py``; relay adds no grant."""
        for revision, text in self.texts():
            with self.subTest(revision=revision.commit[:8]):
                added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+"))
                self.assertNotRegex(added, r"_BOUND|_private_turn_admission|release\(|\.bind\(")

    def test_the_two_revisions_carry_the_same_relay_change(self):
        """The host paths the relay patch amends are unchanged between the revisions: only index lines differ."""
        bodies = [[line for line in text.splitlines() if not line.startswith("index ")]
                  for _, text in self.texts()]
        self.assertEqual(bodies[0], bodies[1])

    def test_no_lease_or_ticket_value_is_logged_or_persisted_by_the_added_code(self):
        for revision, text in self.texts():
            with self.subTest(revision=revision.commit[:8]):
                added = "\n".join(line[1:] for line in text.splitlines() if line.startswith("+") and not line.startswith("+++"))
                for line in added.splitlines():
                    if re.search(r"_log\.|logger\.|print\(|write_text|open\(", line):
                        self.assertNotRegex(line, r"lease|secret|ticket\b", line)

    def test_a_relay_never_hands_a_ticket_or_lease_to_the_client(self):
        for revision, text in self.texts():
            with self.subTest(revision=revision.commit[:8]):
                self.assertNotRegex(text, r"\+.*(ws|client)\.send_(text|bytes)\([^)]*(lease|ticket)")


@unittest.skipUnless(SOURCE, "set PALIMPSEST_HERMES_RELAY_SOURCE to a Hermes checkout that has the pinned commits")
class RealHost(unittest.TestCase):
    def test_the_patch_applies_after_the_base_and_a_real_relay_is_admitted_then_revoked(self):
        for revision in admission.REVISIONS.values():
            if SELECTED and not any(revision.commit.startswith(prefix) for prefix in SELECTED):
                continue
            with self.subTest(revision=revision.commit[:8]), \
                    tempfile.TemporaryDirectory(prefix="palimpsest-relay-host-") as temp:
                host = Path(temp) / "host"
                host.mkdir()
                archive = subprocess.run(["git", "-C", SOURCE, "archive", revision.commit], capture_output=True)
                self.assertEqual(archive.returncode, 0, archive.stderr)
                self.assertEqual(subprocess.run(["tar", "-x", "-C", str(host)], input=archive.stdout).returncode, 0)
                self.assertEqual(_git("init", "-q", cwd=host).returncode, 0)
                for patch in (revision.base_patch, *admission.relay_sequence(revision)):
                    result = _git("apply", "--check", str(patch), cwd=host)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(_git("apply", str(patch), cwd=host).returncode, 0)
                # Applying the relay patch first (without the base) must be refused: it amends the base's module.
                lone = Path(temp) / "lone"
                lone.mkdir()
                self.assertEqual(subprocess.run(["tar", "-x", "-C", str(lone)], input=archive.stdout).returncode, 0)
                _git("init", "-q", cwd=lone)
                self.assertNotEqual(_git("apply", "--check", str(revision.relay_patch), cwd=lone).returncode, 0)
                target = host / "tests" / "gateway" / "test_private_relay_acceptance.py"
                content = ACCEPTANCE.read_bytes()
                if len(admission.relay_sequence(revision)) > 1:
                    content += b'\n' + (ROOT / 'tests/hermes_dashboard_ticket_cases.py').read_bytes()
                target.write_bytes(content)
                env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
                env.pop("HERMES_HOME", None)
                result = subprocess.run(
                    [os.environ.get("PALIMPSEST_HERMES_RELAY_PYTHON", sys.executable), "-B", "-m", "pytest",
                     "tests/gateway/test_private_relay_acceptance.py", "-q", "-p", "no:cacheprovider"],
                    cwd=host, env=env, capture_output=True, text=True, timeout=900)
                self.assertEqual(result.returncode, 0, (result.stdout or "")[-3000:])
                self.assertRegex(result.stdout, r"\d+ passed")


if __name__ == "__main__":
    unittest.main()
