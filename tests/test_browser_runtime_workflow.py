from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.browser_runtime_artifact import _load_trust_config

ROOT = Path(__file__).resolve().parents[1]


class BrowserRuntimeWorkflowTests(unittest.TestCase):
    def _run_prepare_script(self, closure_flag: str | None, codename: str = "noble"):
        temp = tempfile.TemporaryDirectory(prefix="browser-runtime-apt-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        os_release = root / "os-release"
        os_release.write_text(f"ID=ubuntu\nVERSION_CODENAME={codename}\n", encoding="utf-8")
        script = root / "prepare-browser-libs.sh"
        source = (ROOT / "scripts/prepare-browser-libs.sh").read_text(encoding="utf-8")
        self.assertIn(". /etc/os-release", source)
        script.write_text(source.replace(". /etc/os-release", f". {os_release}", 1), encoding="utf-8")
        function_env = root / "bash-env"
        function_env.write_text(
            "apt-get() {\n"
            "  printf '%s\\n' --CALL-- \"$@\" >> \"$APT_LOG\"\n"
            "  for arg in \"$@\"; do\n"
            "    case \"$arg\" in Dir::State::status=*)\n"
            "      file=\"${arg#*=}\"\n"
            "      printf 'STATUS mode=%s bytes=%s\\n' \"$(stat -c %a \"$file\")\" \"$(stat -c %s \"$file\")\" >> \"$APT_LOG\"\n"
            "      ;;\n"
            "    esac\n"
            "  done\n"
            "}\n"
            "dpkg-deb() { return 0; }\n",
            encoding="utf-8",
        )
        apt_log = root / "apt-args.log"
        runtime_root = root / "runtime"
        github_env = root / "github-env"
        env = {
            **os.environ,
            "BASH_ENV": str(function_env),
            "APT_LOG": str(apt_log),
            "BROWSER_RUNTIME_ROOT": str(runtime_root),
            "GITHUB_ENV": str(github_env),
        }
        if closure_flag is not None:
            env["BROWSER_RUNTIME_FULL_APT_CLOSURE"] = closure_flag
        else:
            env.pop("BROWSER_RUNTIME_FULL_APT_CLOSURE", None)
        completed = subprocess.run(
            ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
        )
        return completed, apt_log, runtime_root

    def test_producer_full_dependency_closure_uses_empty_private_dpkg_status(self):
        completed, apt_log, runtime_root = self._run_prepare_script("1")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        logged = apt_log.read_text(encoding="utf-8")
        self.assertIn(f"Dir::State::status={runtime_root}/etc/dpkg-status-empty.", logged)
        self.assertIn("STATUS mode=600 bytes=0", logged)
        sources = (runtime_root / "etc/sources.list").read_text(encoding="utf-8")
        self.assertIn("signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg", sources)
        self.assertIn("archive.ubuntu.com/ubuntu noble main universe", sources)
        self.assertIn("archive.ubuntu.com/ubuntu noble-updates main universe", sources)
        self.assertIn("security.ubuntu.com/ubuntu noble-security main universe", sources)

    def test_default_dependency_selection_remains_baseline_aware(self):
        for flag in (None, "0"):
            with self.subTest(flag=flag):
                completed, apt_log, _runtime_root = self._run_prepare_script(flag)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertNotIn("Dir::State::status=", apt_log.read_text(encoding="utf-8"))

    def test_unsupported_host_release_fails_with_diagnostic_before_apt(self):
        completed, apt_log, _runtime_root = self._run_prepare_script(None, "resolute")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("does not support Ubuntu release resolute", completed.stderr)
        self.assertFalse(apt_log.exists())

    def test_generated_fontconfig_prefers_bundled_family_over_host_copy(self):
        fc_match = shutil.which("fc-match")
        if not fc_match:
            self.skipTest("fontconfig tools are unavailable")
        host_env = os.environ.copy()
        host_env.pop("FONTCONFIG_FILE", None)
        host_font = subprocess.run(
            [fc_match, "-f", "%{file}", "Liberation Sans"],
            env=host_env, check=True, capture_output=True, text=True,
        ).stdout
        self.assertTrue(Path(host_font).is_file(), host_font)

        completed, _apt_log, runtime_root = self._run_prepare_script(None)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        bundled_dir = runtime_root / "libroot/usr/share/fonts/truetype/fixture"
        bundled_dir.mkdir(parents=True)
        bundled_font = bundled_dir / "LiberationSans-Regular.ttf"
        shutil.copyfile(host_font, bundled_font)

        config = (runtime_root / "fonts.conf").read_text(encoding="utf-8")
        include = config.index("/etc/fonts/fonts.conf")
        reset = config.index("<reset-dirs/>")
        bundled = config.index("<dir>")
        self.assertLess(include, reset)
        self.assertLess(reset, bundled)

        env = {**host_env, "FONTCONFIG_FILE": str(runtime_root / "fonts.conf")}
        selected = subprocess.run(
            [fc_match, "-f", "%{file}", "Liberation Sans"],
            env=env, check=True, capture_output=True, text=True,
        ).stdout
        self.assertEqual(selected, str(bundled_font))
        self.assertNotEqual(selected, host_font)

    def test_invalid_full_closure_flag_refuses_before_apt(self):
        completed, apt_log, _runtime_root = self._run_prepare_script("true")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("must be 0 or 1", completed.stderr)
        self.assertFalse(apt_log.exists())

    def test_producer_is_main_only_rootless_and_uses_github_attestation(self):
        workflow = (ROOT / ".github/workflows/browser-runtime.yml").read_text(encoding="utf-8")
        self.assertIn("if: github.ref == 'refs/heads/main'", workflow)
        self.assertIn("id-token: write", workflow)
        self.assertIn("attestations: write", workflow)
        self.assertIn("actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6", workflow)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", workflow)
        self.assertIn("retention-days: 30", workflow)
        self.assertIn("scripts/browser_runtime_artifact.py pack", workflow)
        build_step = workflow.split("- name: Build rootless runtime and deterministic archive\n", 1)[1].split(
            "- name: Read pinned browser artifact trust mode\n", 1
        )[0]
        self.assertIn('BROWSER_RUNTIME_FULL_APT_CLOSURE: "1"', build_step)
        self.assertIn('--runtime-root "$BROWSER_RUNTIME_ROOT"', build_step)
        self.assertIn('--debs "$BROWSER_RUNTIME_ROOT/archives"', build_step)
        selected = _load_trust_config(ROOT / "scripts/browser-runtime-trust.json")
        self.assertIn(selected["mode"], ("native", "operator-key"))
        if selected["mode"] == "operator-key":
            self.assertIsNotNone(selected["active_key"])
        else:
            self.assertIsNone(selected["active_key"])
        self.assertIn("if: steps.trust-mode.outputs.mode == 'native'", workflow)
        # The public snapshot ships no operator signing key: the operator-key
        # signing step and its repository secret are intentionally omitted, so
        # the producer follows the native-attestation route only.
        self.assertNotIn("${{ secrets.", workflow)
        self.assertNotIn("scripts/browser_runtime_artifact.py sign", workflow)
        self.assertNotIn("sudo ", workflow)

    def test_consumer_verifies_identity_and_content_before_install_and_has_fallback(self):
        script = (ROOT / "scripts/use-browser-runtime-artifact.sh").read_text(encoding="utf-8")
        run_identity = script.index("browser_runtime_artifact.py\" verify-run")
        attest = script.index('"$gh_bin" attestation verify')
        content = script.index("browser_runtime_artifact.py\" verify \\")
        signed_verify = script.index("browser_runtime_artifact.py\" verify-signature")
        install = script.index("browser_runtime_artifact.py\" install")
        fallback = script.index("prepare-browser-libs.sh")
        self.assertNotIn("BROWSER_RUNTIME_FULL_APT_CLOSURE", script)
        self.assertLess(run_identity, attest)
        self.assertLess(attest, content)
        self.assertLess(script.index('"$gh_bin" api'), signed_verify)
        self.assertLess(signed_verify, install)
        self.assertLess(content, install)
        self.assertLess(install, fallback)
        self.assertIn("--source-ref refs/heads/main", script)
        self.assertIn("--source-digest \"$producer_commit\"", script)
        self.assertIn("--signer-workflow", script)
        self.assertIn("verify-signature", script)
        self.assertIn("trust_mode", script)
        self.assertIn("run-metadata", script)
        self.assertIn("2.102.0", script)
        local_ui = (ROOT / ".github/workflows/local-ui.yml").read_text()
        self.assertIn("if-no-files-found", (ROOT / ".github/workflows/browser-runtime.yml").read_text())
        # The public snapshot keeps a single bounded GitHub CLI bootstrap in the
        # runtime-preparation step; the study fetch that carried a second
        # bootstrap is not shipped.
        self.assertEqual(local_ui.count("scripts/bootstrap-github-cli.sh"), 1)

    def test_local_ui_runs_real_font_render_check_after_runtime_install(self):
        workflow = (ROOT / ".github/workflows/local-ui.yml").read_text(encoding="utf-8")
        self.assertIn("bash scripts/use-browser-runtime-artifact.sh", workflow)
        self.assertIn("node ui/test-browser-runtime-font.cjs", workflow)
        self.assertIn("attestations: read", workflow)
        self.assertIn("actions: read", workflow)
        self.assertLess(workflow.index("npx --no-install playwright install chromium"),
                        workflow.index("node ui/test-browser-runtime-font.cjs"))
        test = (ROOT / "ui/test-browser-runtime-font.cjs").read_text(encoding="utf-8")
        self.assertIn("chromium.launch", test)
        self.assertIn("document.fonts.load", test)
        self.assertIn("fc-match", test)
        self.assertIn("libroot/", test)

    def test_local_ui_total_budget_preserves_complete_browser_and_settings_gates(self):
        # Run42614164535 exhausted 20m with cold setup consuming over nine
        # minutes. Its still-progressing npm test and final settings gate
        # must both fit; do not trade test content for a green workflow.
        import yaml

        workflow = yaml.safe_load((ROOT / ".github/workflows/local-ui.yml").read_text())
        browser = workflow["jobs"]["browser"]
        self.assertEqual(browser["timeout-minutes"], 30)
        commands = [step.get("run") for step in browser["steps"]]
        self.assertIn("npm test", commands)
        self.assertIn("node test-settings.cjs", commands)
        self.assertLess(commands.index("npm test"), commands.index("node test-settings.cjs"))
        self.assertLess(commands.index("python3 ../scripts/pr_ui_tests.py"), commands.index("node test-settings.cjs"))
        for command in ("npm test", "python3 ../scripts/pr_ui_tests.py", "node test-settings.cjs"):
            step = next(step for step in browser["steps"] if step.get("run") == command)
            self.assertNotIn("continue-on-error", step)
            # Setup and both gates must share the same docs-only decision.
            suffix = {"npm test": " && github.event_name != 'pull_request'",
                      "python3 ../scripts/pr_ui_tests.py": " && github.event_name == 'pull_request'"}
            self.assertEqual(step["if"], "steps.browser_scope.outputs.run_browser != 'false'" + suffix.get(command, ""))

    def test_browser_runtime_preparation_uses_runner_scratch_not_small_shm(self):
        workflow = (ROOT / ".github/workflows/local-ui.yml").read_text(encoding="utf-8")
        prepare_step = workflow.split("- name: Prepare rootless browser runtime\n", 1)[1].split(
            "      - run: npx --no-install playwright install chromium\n", 1
        )[0]
        self.assertIn("TMPDIR: ${{ runner.temp }}", prepare_step)
        self.assertIn("GH_TOKEN: ${{ github.token }}", prepare_step)
        self.assertIn("      TMPDIR: /dev/shm", workflow)
        self.assertIn("          TMPDIR: ${{ runner.temp }}", workflow)


if __name__ == "__main__":
    unittest.main()
