"""Regression checks for the tagged-release artifact contract."""

import hashlib
import os
import re
import subprocess
import tarfile
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release-gates.yml"
IMAGE_ARCHIVE = "palimpsest-memory-linux-amd64.tar.gz"


class ReleaseArtifactWorkflowTests(unittest.TestCase):
    def run_command(self, name):
        step = re.search(
            rf"^      - name: {re.escape(name)}\n(?:^ {{8}}\S.*\n|^ {{10}}\S.*\n)*?"
            r"^        run: \|\n((?:^ {10}.*\n|^\n)+)",
            WORKFLOW.read_text(),
            re.MULTILINE,
        )
        if step is None:
            self.fail(f"missing shell block for {name}")
        return textwrap.dedent(step[1])

    def test_combined_checksums_cover_only_the_three_release_files(self):
        names = (
            "palimpsest_memory-0.14.8-py3-none-any.whl",
            "palimpsest_memory-0.14.8.tar.gz",
            IMAGE_ARCHIVE,
        )
        for unexpected in (None, ".env", "stale.whl", "missing image"):
            with self.subTest(unexpected=unexpected), tempfile.TemporaryDirectory() as tmp:
                dist = Path(tmp) / "dist"
                dist.mkdir()
                payloads = {name: f"fixture {name}".encode() for name in names}
                if unexpected == "missing image":
                    del payloads[IMAGE_ARCHIVE]
                elif unexpected:
                    payloads[unexpected] = b"must not be staged"
                for name, contents in payloads.items():
                    (dist / name).write_bytes(contents)
                result = subprocess.run(
                    ["bash", "-eo", "pipefail", "-c", self.run_command("Assemble release checksums")],
                    cwd=tmp, capture_output=True, text=True, check=False,
                )
                checksums = dist / "SHA256SUMS"
                if unexpected:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(checksums.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        set(checksums.read_text().splitlines()),
                        {f"{hashlib.sha256(contents).hexdigest()}  {name}"
                         for name, contents in payloads.items()},
                    )

    def test_successful_runs_upload_after_all_gates_in_private_and_public_repos(self):
        text = WORKFLOW.read_text()
        action = "uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
        self.assertEqual(text.count(action), 1)
        before, upload = text.split(action)
        for name in (
            "Run the static release contract", "Run the full test suite",
            "Run deterministic evaluation", "Self-index the tagged revision",
            "Validate compose configuration", "Run versioned adversarial-v1 gate",
            "Build the release image", "Smoke the standalone release image",
            "Build the Python release artifacts", "Export the standalone release image",
            "Assemble release checksums",
        ):
            self.assertIn(f"- name: {name}\n", before)
        self.assertIn("if: ${{ success() }}", upload)
        self.assertRegex(upload, r"retention-days: (?:[1-9]|[12][0-9]|30)\b")
        self.assertIn("if-no-files-found: error", upload)
        self.assertIn("path: dist/", upload)
        self.assertNotIn("      - ", upload)
        self.assertNotRegex(text, r"\b(?:write-all|(?:contents|packages|actions|id-token): write)\b")
        self.assertNotRegex(text, r"\b(?:gh release|twine upload|docker push)\b")

    def test_docker_smoke_runs_after_loading_the_exported_image(self):
        text = WORKFLOW.read_text()
        export = text.index("- name: Export the standalone release image")
        reload = text.index("- name: Reload the standalone release image")
        smoke = text.index("- name: Smoke the standalone release image")
        self.assertLess(export, reload)
        self.assertLess(reload, smoke)
        command = self.run_command("Reload the standalone release image")
        self.assertIn('docker image rm "$IMAGE_REF"', command)
        self.assertIn('docker image load --input "dist/palimpsest-memory-linux-amd64.tar.gz"', command)
        self.assertIn('org.opencontainers.image.revision', command)
        self.assertIn('org.opencontainers.image.version', command)
        self.assertIn('org.opencontainers.image.source', command)

    def test_runtime_image_includes_glab_license_from_verified_source(self):
        runtime = (WORKFLOW.parents[2] / "Dockerfile").read_text().split("FROM python:", 1)[1]
        self.assertIn("COPY --from=glab-build /src/LICENSE /usr/share/doc/glab/copyright", runtime.splitlines())

    def test_compose_build_context_does_not_inherit_workspace_files(self):
        command = self.run_command("Build the release image")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "source"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            inputs = ("Dockerfile", ".dockerignore", "compose.yaml", "pyproject.toml", "README.md",
                      "LICENSE", "palimpsest/module.py", "adapters/module.py", "contracts/module.py",
                      "integrations/__init__.py", "integrations/README.md",
                      "integrations/hermes/__init__.py", "integrations/hermes/data/hermes-memory-provider-store-a428f534.patch",
                      "integrations/opencode/__init__.py", "integrations/claude_code/__init__.py",
                      "integrations/opencode/config.py", "integrations/opencode/README.md",
                      "integrations/opencode/plugin/index.js", "integrations/opencode/plugin/package.json",
                      "integrations/opencode/native_plugin.py",
                      "integrations/codex/__init__.py", "integrations/codex/config.py", "integrations/codex/README.md",
                      "integrations/codex/plugin/.codex-plugin/plugin.json", "integrations/openclaw/__init__.py", "integrations/openclaw/setup.py",
                      "integrations/openclaw/README.md", "integrations/openclaw/index.js",
                      "integrations/openclaw/lib/plugin.js", "integrations/openclaw/openclaw.plugin.json",
                      "integrations/openclaw/package.json", "integrations/openclaw/tests/plugin.test.js",
                      "integrations/claude_code/plugin/.claude-plugin/plugin.json",
                      "integrations/claude_code/plugin/.claude-plugin/icon.png",
                      "evaluation/manifest.json")
            for name in inputs:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('[project]\nversion="0.14.8"\n' if name == "pyproject.toml" else "committed")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "initial"], cwd=repo, check=True)
            venv = repo / ".venv-release/bin"
            venv.mkdir(parents=True)
            (venv / "python").symlink_to(os.sys.executable)
            (repo / "README.md").write_text("unstaged")
            (repo / ".env").write_text("untracked")
            (repo / "palimpsest/.env").write_text("untracked nested")
            output = root / "github-output"
            # BASH_ENV works even when CI puts TMPDIR on a noexec mount.
            docker = root / "docker-fixture.sh"
            docker.write_text(textwrap.dedent('''\
                docker() {
                  case "$*" in
                    'compose build palimpsest')
                      [[ "$PWD" != "$WORKSPACE_FIXTURE" && ! -e .git && ! -e .env && ! -e palimpsest/.env && ! -e evaluation ]] || return 9
                      [[ "$(<README.md)" == committed && -f Dockerfile && -f compose.yaml ]] || return 9
                      [[ -f integrations/openclaw/lib/plugin.js && -f integrations/openclaw/openclaw.plugin.json && ! -e integrations/openclaw/tests ]] || return 9
                      [[ -f integrations/opencode/__init__.py && -f integrations/opencode/config.py && -f integrations/opencode/README.md ]] || return 9
                      [[ -f integrations/codex/__init__.py && -f integrations/codex/config.py && -f integrations/codex/README.md ]] || return 9
                      [[ ! -e integrations/codex/plugin ]] || return 9
                      [[ ! -e integrations/opencode/plugin && ! -e integrations/opencode/native_plugin.py ]] || return 9
                      [[ "$DOCKER_DEFAULT_PLATFORM" == linux/amd64 && "$PALIMPSEST_PACKAGE_VERSION" == 0.14.8 ]];;
                    'compose config --images') echo palimpsest-memory:fixture;;
                    'image inspect '*) echo "${IMAGE_PLATFORM_FIXTURE:-linux/amd64}";;
                    *) return 9;;
                  esac
                }
                '''))
            env = dict(os.environ, BASH_ENV=str(docker), GITHUB_OUTPUT=str(output),
                       WORKSPACE_FIXTURE=str(repo))
            args = ["bash", "-eo", "pipefail", "-c", command]
            result = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_text(), "image=palimpsest-memory:fixture\n")

            output.unlink()
            result = subprocess.run(args, cwd=repo, env=dict(env, IMAGE_PLATFORM_FIXTURE="linux/arm64"),
                                    capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())

            extra = "integrations/claude_code/plugin/.claude-plugin/other.png"
            (repo / extra).write_bytes(b"unexpected")
            subprocess.run(["git", "add", "-f", extra], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "unexpected plugin file"], cwd=repo, check=True)
            result = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsafe file in tagged Docker context", result.stderr)
            self.assertFalse(output.exists())
            subprocess.run(["git", "rm", "-q", extra], cwd=repo, check=True)
            subprocess.run(["git", "add", "-f", "palimpsest/.env"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "tracked secret-shaped file"], cwd=repo, check=True)
            result = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsafe file in tagged Docker context", result.stderr)
            self.assertFalse(output.exists())

    def test_production_docker_inputs_exclude_experimental_opencode_plugin(self):
        build = self.run_command("Build the release image")
        start = build.index("git archive HEAD --")
        archive = build[start:].split("\n\n", 1)[0].replace("\\\n", " ")
        tokens = archive.split()
        for keeper in (
            "integrations/opencode/__init__.py",
            "integrations/opencode/config.py",
            "integrations/opencode/README.md",
        ):
            self.assertIn(keeper, tokens)
        self.assertNotIn("integrations/opencode", tokens)
        for excluded in ("integrations/opencode/plugin", "integrations/opencode/native_plugin.py"):
            self.assertNotIn(excluded, tokens)
        patterns = [
            line.strip()
            for line in (ROOT / ".dockerignore").read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for experimental in (
            "integrations/opencode/plugin",
            "integrations/opencode/plugin/index.js",
            "integrations/opencode/native_plugin.py",
        ):
            self.assertTrue(
                any(experimental == p or experimental.startswith(p.rstrip("/") + "/") for p in patterns),
                experimental,
            )
        for keeper in (
            "integrations/opencode/__init__.py",
            "integrations/opencode/config.py",
            "integrations/opencode/README.md",
        ):
            self.assertFalse(
                any(keeper == p or keeper.startswith(p.rstrip("/") + "/") for p in patterns),
                keeper,
            )

    def test_failed_image_save_cannot_leave_an_uploadable_archive(self):
        command = self.run_command("Export the standalone release image")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            dist.mkdir()
            (root / "manifest.json").write_text("[]")
            (root / "other.json").write_text("[]")
            docker = root / "docker-fixture.sh"
            docker.write_text(textwrap.dedent('''\
                docker() {
                  [[ "$*" == 'image save --platform linux/amd64 palimpsest-memory:fixture' ]] || return 9
                  tar -cf - "$SAVE_MEMBER"
                  return "$SAVE_STATUS"
                }
                '''))
            env = dict(os.environ, BASH_ENV=str(docker), IMAGE_REF="palimpsest-memory:fixture",
                       SAVE_MEMBER="manifest.json")
            args = ["bash", "-eo", "pipefail", "-c", command]
            failed = subprocess.run(args, cwd=root, env=dict(env, SAVE_STATUS="1"), check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(list(dist.iterdir()), [])

            invalid = subprocess.run(args, cwd=root, env=dict(env, SAVE_STATUS="0", SAVE_MEMBER="other.json"),
                                     capture_output=True, text=True, check=False)
            self.assertNotEqual(invalid.returncode, 0)
            self.assertEqual(list(dist.iterdir()), [])

            subprocess.run(args, cwd=root, env=dict(env, SAVE_STATUS="0"), check=True)
            self.assertEqual(list(dist.iterdir()), [dist / IMAGE_ARCHIVE])
            with tarfile.open(dist / IMAGE_ARCHIVE, "r:gz") as archive:
                self.assertEqual(archive.getnames(), ["manifest.json"])
