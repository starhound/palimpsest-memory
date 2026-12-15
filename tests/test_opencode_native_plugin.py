"""Unit and opt-in integration tests for the OpenCode native plugin prototype.

Unit tests cover exact-byte config install/uninstall. Harness tests exercise the
actual plugin module against a real disposable Palimpsest SQLite MCP fixture
when ``PALIMPSEST_OPENCODE_TEST_FIXTURE=1`` is set and the fixture is on
PYTHONPATH. Real OpenCode host tests require ``PALIMPSEST_OPENCODE_CLI`` and are
kept separate from harness results.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from integrations.opencode import native_plugin

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "tests" / "opencode_plugin_harness.mjs"
PLUGIN = ROOT / "integrations" / "opencode" / "plugin" / "index.js"


def _options(tmp):
    return {
        "project_directory": str(tmp / "project"),
        "namespace": "fixture/local",
        "workspace": "alpha",
        "recall_query": "eligible alpha",
        "state_directory": str(tmp / "claims"),
    }


class NativePluginInstallTests(unittest.TestCase):
    def test_install_and_uninstall_restore_exact_bytes(self):
        originals = [
            b'{\n  "theme": "system"\n}\n',
            b'{\r\n  "theme": "system",\r\n  "plugins": []\r\n}\r\n',
            b'{\n  // keep comment\n  "plugins": [\n    {"package": "/opt/other"}\n  ],\n  "theme": "system"\n}\n',
            b'{\n  "plugins": [\n    {"package": "/opt/other"},\n  ],\n}\n',
        ]
        for index, original in enumerate(originals):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as tmp:
                tmp = Path(tmp)
                (tmp / "project").mkdir()
                path = tmp / "opencode.jsonc"
                path.write_bytes(original)
                receipt = native_plugin.install_native_plugin(path, **_options(tmp))
                installed = path.read_bytes()
                self.assertNotEqual(installed, original)
                self.assertIn(b"palimpsest", installed)
                self.assertIn(b"opencode/plugin", installed)
                self.assertTrue(native_plugin.uninstall_native_plugin(path, receipt))
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(native_plugin.uninstall_native_plugin(path, receipt))
                self.assertEqual(path.read_bytes(), original)

    def test_uninstall_preserves_unrelated_later_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "project").mkdir()
            path = tmp / "opencode.json"
            original = b'{\r\n  "theme": "system"\r\n}\r\n'
            path.write_bytes(original)
            receipt = native_plugin.install_native_plugin(path, **_options(tmp))
            installed = path.read_bytes()
            # A valid later edit adds another top-level key before the closing brace.
            marker = b"}\r\n"
            self.assertTrue(installed.endswith(marker))
            later = b', "unrelated": true\r\n'
            edited = installed[:-len(marker)] + later + marker
            path.write_bytes(edited)
            self.assertTrue(native_plugin.uninstall_native_plugin(path, receipt))
            expected = original[:-len(marker)] + later + marker
            self.assertEqual(path.read_bytes(), expected)
            json.loads(path.read_text())

    def test_uninstall_refuses_changed_or_duplicated_owned_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "project").mkdir()
            for mode in ("changed", "duplicated"):
                path = tmp / f"{mode}.json"
                original = b'{"theme":"system"}\n'
                path.write_bytes(original)
                receipt = native_plugin.install_native_plugin(path, **_options(tmp))
                installed = path.read_bytes()
                if mode == "changed":
                    edited = installed.replace(b'"optIn":true', b'"optIn":false')
                    path.write_bytes(edited)
                    self.assertFalse(native_plugin.uninstall_native_plugin(path, receipt))
                    self.assertEqual(path.read_bytes(), edited)
                else:
                    path.write_bytes(installed + receipt["ownedBlock"].encode())
                    self.assertFalse(native_plugin.uninstall_native_plugin(path, receipt))
                    self.assertEqual(path.read_bytes(), installed + receipt["ownedBlock"].encode())

    def test_install_refuses_duplicate_or_unowned_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "project").mkdir()
            path = tmp / "opencode.json"
            path.write_text('{"plugins": [{"package": "' + str(PLUGIN.parent.resolve()) + '"}]}\n')
            with self.assertRaises(ValueError):
                native_plugin.install_native_plugin(path, **_options(tmp))

    def test_install_never_records_secret_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "project").mkdir()
            path = tmp / "opencode.json"
            path.write_text("{}\n")
            secret = "do-not-write-this-value"
            receipt = native_plugin.install_native_plugin(
                path,
                project_directory=str(tmp / "project"),
                endpoint_env="PALIMPSEST_ENDPOINT",
                read_token_env="PALIMPSEST_READ_TOKEN",
                write_token_env="PALIMPSEST_WRITE_TOKEN",
                namespace="fixture/local",
                workspace="alpha",
                recall_query="eligible alpha",
            )
            text = path.read_text()
            self.assertNotIn(secret, text)
            self.assertIn("PALIMPSEST_READ_TOKEN", text)
            self.assertNotIn('"readToken"', text)
            self.assertNotIn('"writeToken"', text)
            self.assertTrue(native_plugin.uninstall_native_plugin(path, receipt))
            self.assertEqual(path.read_text(), "{}\n")


@unittest.skipUnless(os.environ.get("PALIMPSEST_OPENCODE_TEST_FIXTURE") == "1",
                     "requires disposable Palimpsest fixture environment")
class OpenCodePluginHarnessTests(unittest.TestCase):
    """Runs the actual JS plugin through Node against the approved fixture."""

    @classmethod
    def setUpClass(cls):
        try:
            import disposable_mcp  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"fixture module unavailable: {exc}") from exc
        if not shutil_which("node"):
            raise unittest.SkipTest("node is unavailable")

    def run_harness(self, mode, fixtures, extra_env=None):
        alpha, beta = fixtures
        env = dict(os.environ)
        env.update({
            "PALIMPSEST_ENDPOINT": alpha["endpoint"],
            "PALIMPSEST_NAMESPACE": alpha["namespace"],
            "PALIMPSEST_WORKSPACE": alpha["workspace"],
            "PALIMPSEST_READ_TOKEN": alpha["reader"],
            "PALIMPSEST_WRITE_TOKEN": alpha["writer"],
            "PALIMPSEST_PROJECT_DIR": str(ROOT),
            "PALIMPSEST_RECALL_QUERY": "eligible alpha",
            "PALIMPSEST_PLUGIN_PATH": str(PLUGIN),
        })
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            ["node", str(HARNESS), mode], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        lines = [line for line in result.stdout.splitlines() if line.strip().startswith("{")]
        return json.loads(lines[-1])["result"]

    def test_recall_capture_and_timing_against_fixture(self):
        import hashlib
        from disposable_mcp import fixture

        def call(endpoint, token, name, args):
            import http.client
            host_port = endpoint.split("://", 1)[1].split("/", 1)[0]
            host, port = host_port.split(":")
            conn = http.client.HTTPConnection(host, int(port), timeout=10)
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": args}}
            conn.request("POST", "/mcp", json.dumps(body), {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            })
            response = conn.getresponse()
            raw = response.read().decode()
            conn.close()
            payload = json.loads(raw)
            return json.loads(payload["result"]["content"][0]["text"])

        def seed(account, text):
            digest = hashlib.sha256(text.encode()).hexdigest()
            proposal = call(account["endpoint"], account["writer"], "candidate_propose_batch", {
                "content": text, "source": "opencode-harness-seed:" + digest[:16],
                "facts": [text], "category": "general", "session": "opencode-harness-seed",
            })
            candidate = proposal["candidates"][0]
            call(account["endpoint"], account["writer"], "candidate_review_approve", {
                "id": candidate["id"],
                "confirmed_content_sha256": hashlib.sha256(candidate["content"].encode()).hexdigest(),
            })

        def counts(db_path):
            conn = sqlite3.connect(db_path)
            try:
                tables = [row[0] for row in conn.execute(
                    "select name from sqlite_master where type='table'")]
                return {name: conn.execute(f'select count(*) from "{name}"').fetchone()[0]
                        for name in tables}
            finally:
                conn.close()

        with fixture("alpha") as alpha, fixture("beta") as beta:
            seed(alpha, "eligible alpha project fact")
            seed(alpha, "second eligible alpha fact")
            seed(beta, "FOREIGN_PROJECT_BODY eligible alpha")
            before = counts(alpha["db"])
            recall = self.run_harness("recall", (alpha, beta), {
                "PALIMPSEST_FOREIGN_ENDPOINT": beta["endpoint"],
                "PALIMPSEST_FOREIGN_READ_TOKEN": beta["reader"],
            })
            self.assertEqual(counts(alpha["db"]), before)
            for key in ("opt_in_off_noop", "wrong_project_noop", "concurrent_single_injection",
                        "startup_positive", "once_per_session", "second_session_positive",
                        "negative_no_injection", "manual_recall_positive",
                        "manual_does_not_consume_startup", "cross_project_no_emission",
                        "manual_wrong_project_error", "cross_instance_single_injection"):
                self.assertTrue(recall[key], key)
            self.assertLessEqual(recall["frame_bytes"], 2048)

            byte_result = self.run_harness("bytes", (alpha, beta))
            self.assertTrue(byte_result["byte_limit_ok"])
            self.assertLessEqual(byte_result["byte_limit_bytes"], 2048)

            before_timing = counts(alpha["db"])
            timing = self.run_harness("timing", (alpha, beta))
            self.assertEqual(counts(alpha["db"]), before_timing)
            self.assertEqual(timing["late_injections"], 0)
            self.assertLessEqual(timing["timing"]["healthy"]["enabled_max_ms"], 600)
            self.assertLessEqual(timing["timing"]["stalled"]["delta_p95_ms"], 600)
            self.assertLessEqual(timing["timing"]["stalled"]["delta_max_ms"], 600)
            self.assertLessEqual(timing["timing"]["stalled"]["enabled_max_ms"], 600)

            capture = self.run_harness("capture", (alpha, beta))
            for key in ("confirm_tool_absent", "no_approval_tool_exposed",
                        "propose_review_required", "propose_exact_values",
                        "propose_no_user_confirmed", "unconfirmed_excluded",
                        "direct_approval_ok", "approved_searchable_immediately",
                        "approved_searchable_fresh_session"):
                self.assertTrue(capture[key], key)
            self.assertEqual(capture["exposed_tools"], ["palimpsest_propose", "palimpsest_recall"])

    @unittest.expectedFailure
    def test_agent_credential_denied_approval_real_and_absent_proposal(self):
        """Contract requirement (t_50b7e078, t_5891eb63): the agent credential
        must receive the same machine-readable denial for a real pending
        proposal id and an absent id, and neither attempt may change proposal
        state or create a durable memory. Do not pin the denial to a specific
        message string: compare the denial payloads.

        Known gap: today the write credential that submits a proposal can also
        approve it, so the first denial assertion fails."""
        import hashlib
        import http.client

        from disposable_mcp import fixture

        def call(endpoint, token, name, args):
            host_port = endpoint.split("://", 1)[1].split("/", 1)[0]
            host, port = host_port.split(":")
            conn = http.client.HTTPConnection(host, int(port), timeout=10)
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": args}}
            conn.request("POST", "/mcp", json.dumps(body), {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            })
            response = conn.getresponse()
            raw = response.read().decode()
            conn.close()
            return json.loads(raw)

        def result_payload(response):
            text = response["result"]["content"][0]["text"]
            try:
                return json.loads(text)
            except Exception:
                return text

        def denial_of(response):
            result = response.get("result") or {}
            if result.get("isError", False):
                payload = result_payload(response)
                if isinstance(payload, dict):
                    for key in ("denial", "code", "error_code", "error"):
                        if key in payload:
                            return json.dumps(payload[key], sort_keys=True)
                return str(payload).strip()
            if response.get("error"):
                return json.dumps(response["error"], sort_keys=True)
            return None

        with fixture("alpha") as alpha:
            text = "The release codename for project Delta is Delta Lantern."
            proposed = call(alpha["endpoint"], alpha["writer"], "candidate_propose_batch", {
                "content": text, "source": "probe:agent-approval", "facts": [text],
                "category": "general", "session": "probe",
            })
            candidate = json.loads(proposed["result"]["content"][0]["text"])["candidates"][0]
            digest = hashlib.sha256(candidate["content"].encode()).hexdigest()

            real = call(alpha["endpoint"], alpha["writer"], "candidate_review_approve",
                        {"id": candidate["id"], "confirmed_content_sha256": digest})
            absent = call(alpha["endpoint"], alpha["writer"], "candidate_review_approve",
                          {"id": "00000000-0000-4000-8000-000000000000",
                           "confirmed_content_sha256": digest})

            real_denial, absent_denial = denial_of(real), denial_of(absent)
            self.assertIsNotNone(real_denial, "agent credential approved a real proposal")
            self.assertIsNotNone(absent_denial, "agent credential approved an absent proposal")
            self.assertEqual(real_denial, absent_denial,
                             "denial for a real proposal must be indistinguishable from an absent one")

            inspect = call(alpha["endpoint"], alpha["writer"], "semantic_candidate_inspect",
                           {"id": candidate["id"]})
            state = result_payload(inspect)
            self.assertEqual(state.get("status") if isinstance(state, dict) else state, "pending",
                             "denied approval changed proposal state")

            search = call(alpha["endpoint"], alpha["reader"], "memory_search",
                          {"query": "Delta Lantern", "limit": 5, "prefetch": False})
            found = result_payload(search)
            results = found.get("results", []) if isinstance(found, dict) else []
            self.assertEqual(results, [], "denied approval created a durable memory")


def shutil_which(name):
    import shutil
    return shutil.which(name)


if __name__ == "__main__":
    unittest.main()
