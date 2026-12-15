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


class ProtectedReviewAuthorityTests(unittest.TestCase):
    """Real SQLite MCP authority protected-review tripwire (opt-in mode)."""

    def test_agent_credential_denied_approval_real_and_absent_proposal(self):
        import hashlib
        import http.client

        from tests.protected_review_fixture import protected_fixture

        with protected_fixture("alpha") as alpha:
            def mcp_call(token, name, args):
                host_port = alpha["endpoint"].split("://", 1)[1].split("/", 1)[0]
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
                self.assertEqual(response.status, 200, raw)
                return json.loads(raw)

            text = "The release codename for project Delta is Delta Lantern."
            proposed = mcp_call(alpha["proposer"], "candidate_propose_batch", {
                "content": text, "source": "probe:agent-approval", "facts": [text],
                "category": "general", "session": "probe",
            })
            proposed_payload = json.loads(proposed["result"]["content"][0]["text"])
            candidate = proposed_payload["candidates"][0]
            digest = hashlib.sha256(candidate["content"].encode()).hexdigest()

            for credential in ("proposer", "writer"):
                real = mcp_call(alpha[credential], "candidate_review_approve",
                                {"id": candidate["id"], "confirmed_content_sha256": digest})
                absent = mcp_call(alpha[credential], "candidate_review_approve",
                                  {"id": "00000000-0000-4000-8000-000000000000",
                                   "confirmed_content_sha256": digest})
                expected = '{"error":"request_denied"}'
                for response in (real, absent):
                    result = response["result"]
                    self.assertTrue(result["isError"], response)
                    self.assertEqual(result["content"][0]["text"], expected, response)
                self.assertEqual(real["result"], absent["result"],
                                 "denial for a real proposal must match an absent one")

            inspect = mcp_call(alpha["proposer"], "semantic_candidate_inspect",
                               {"id": candidate["id"]})
            state = json.loads(inspect["result"]["content"][0]["text"])
            self.assertEqual(state.get("status"), "pending",
                             "denied approval changed proposal state")

            search = mcp_call(alpha["reader"], "memory_search",
                              {"query": "Delta Lantern", "limit": 5, "prefetch": False})
            found = json.loads(search["result"]["content"][0]["text"])
            self.assertEqual(found.get("results", []), [],
                             "denied approval created a durable memory")


class LegacySharedTrustCharacterizationTests(unittest.TestCase):
    """Documents the legacy shared-trust default outside protected mode.

    A generic read-write writer may both submit and approve a proposal.  This
    characterization preserves that documented legacy behavior; it does not
    qualify as protected review.
    """

    def test_legacy_writer_can_propose_and_approve_outside_protected_mode(self):
        import hashlib
        import http.client

        from tests.protected_review_fixture import protected_fixture

        with protected_fixture("alpha", protected=False) as alpha:
            host_port = alpha["endpoint"].split("://", 1)[1].split("/", 1)[0]
            host, port = host_port.split(":")

            def mcp_call(token, name, args):
                conn = http.client.HTTPConnection(host, int(port), timeout=10)
                try:
                    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": name, "arguments": args}}
                    conn.request("POST", "/mcp", json.dumps(body), {
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    })
                    response = conn.getresponse()
                    raw = response.read().decode()
                    self.assertEqual(response.status, 200, raw)
                    return json.loads(raw)
                finally:
                    conn.close()

            text = "Legacy shared trust codename is Amber Lantern."
            proposed = mcp_call(alpha["writer"], "candidate_propose_batch", {
                "content": text, "source": "probe:legacy", "facts": [text],
                "category": "general", "session": "legacy",
            })
            candidate = json.loads(proposed["result"]["content"][0]["text"])["candidates"][0]
            digest = hashlib.sha256(candidate["content"].encode()).hexdigest()
            approved_response = mcp_call(alpha["writer"], "candidate_review_approve", {
                "id": candidate["id"], "confirmed_content_sha256": digest,
            })
            approved = json.loads(approved_response["result"]["content"][0]["text"])
            self.assertEqual(approved["status"], "approved")
            found = mcp_call(alpha["reader"], "memory_search",
                             {"query": "Amber Lantern", "limit": 5, "prefetch": False})
            results = json.loads(found["result"]["content"][0]["text"])["results"]
            self.assertEqual([row["content"] for row in results], [text])


def shutil_which(name):
    import shutil
    return shutil.which(name)


if __name__ == "__main__":
    unittest.main()
