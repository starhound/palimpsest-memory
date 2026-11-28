import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import source_connect_cli as cli


class SourceConnectCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fake_rclone = self.root / "rclone-fake"
        self._write_fake_rclone(
            "import sys\n"
            'sys.stdout.write(\'{\\"access_token\\":\\"access-secret\\",\''
            '\'\\"refresh_token\\":\\"refresh-secret\\",\''
            '\'\\"token_type\\":\\"Bearer\\",\''
            '\'\\"expiry\\":\\"2030-01-01T00:00:00Z\\"}\')\n'
        )

    def _write_fake_rclone(self, body):
        self.fake_rclone.write_text(
            "#!" + sys.executable + "\n" + textwrap.dedent(body), encoding="utf-8"
        )
        self.fake_rclone.chmod(0o700)

    @staticmethod
    def _spawn_fake(command, **kwargs):
        # setup-python's interpreter needs its shared-library search path. This
        # belongs to the Python test double, not the real rclone environment.
        environment = dict(kwargs["env"])
        if os.environ.get("LD_LIBRARY_PATH"):
            environment["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        return subprocess.Popen(command, **{**kwargs, "env": environment})

    @staticmethod
    def _describe(provider="google_drive", scopes=None, expires=30):
        if scopes is None:
            scopes = list(next(iter(cli._PROVIDER_SCOPES[provider])))
        return {"provider": provider, "expires_in": expires, "scopes": scopes}

    def _argv(self, dashboard="https://palimpsest.example"):
        return [
            "--dashboard",
            dashboard,
            "--pairing-id",
            "0123456789abcdef0123456789abcdef",
            "--pairing-code",
            "A" * 43,
            "--rclone",
            str(self.fake_rclone),
        ]

    def test_google_credential_scope_alias_matches_backend_read_only_policy(self):
        import json

        token = {
            "access_token": "ACCESS",
            "refresh_token": "REFRESH",
            "token_type": "Bearer",
            "expiry": "2099-01-01T00:00:00Z",
            "scope": "drive.readonly",
        }
        encoded = cli._extract_credential(json.dumps(token).encode(), "google_drive")
        self.assertEqual(json.loads(encoded)["scope"], "drive.readonly")

    def test_google_authorization_uses_readonly_scope_isolated_home_and_auto_completes(
        self,
    ):
        calls = []
        child = {}

        def post(url, payload, timeout=15):
            calls.append((url, payload, timeout))
            if payload["action"] == "describe":
                return self._describe()
            return {"state": "connected", "account_id": "account-private"}

        def spawn(command, **kwargs):
            home = Path(kwargs["cwd"])
            child.update(kwargs=kwargs, home=home, command=command)
            self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((home / "rclone.conf").stat().st_mode), 0o600)
            self.assertEqual(command[1:], ["authorize", "drive"])
            self.assertEqual(kwargs["env"]["RCLONE_DRIVE_SCOPE"], "drive.readonly")
            self.assertNotIn("RCLONE_CONFIG_PASS", kwargs["env"])
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", kwargs["env"])
            self.assertNotIn("RCLONE_CONFIG", kwargs["env"].get("RCLONE_PROFILE", ""))
            return self._spawn_fake(command, **kwargs)

        out, err = self._capture_run(post, spawn)
        self.assertEqual(err, "")
        self.assertEqual(out.count("connected"), 1)
        self.assertNotIn("access-secret", out + err)
        self.assertNotIn("refresh-secret", out + err)
        endpoint = "https://palimpsest.example" + cli.PAIRING_PATH
        self.assertEqual([call[0] for call in calls], [endpoint, endpoint])
        self.assertEqual(
            calls[0][1],
            {
                "action": "describe",
                "pairing_id": "0123456789abcdef0123456789abcdef",
                "code": "A" * 43,
            },
        )
        completed = calls[1][1]
        self.assertEqual(completed["action"], "complete")
        self.assertEqual(completed["pairing_id"], "0123456789abcdef0123456789abcdef")
        self.assertEqual(completed["code"], "A" * 43)
        credential = json.loads(completed["credential_json"])
        self.assertEqual(credential["access_token"], "access-secret")
        self.assertFalse(child["home"].exists())

    def test_onedrive_uses_only_read_scopes_and_rejects_scope_drift_before_process(
        self,
    ):
        calls = []
        spawned = []

        def post(_url, payload, timeout=15):
            calls.append(payload)
            return self._describe(
                "onedrive", ["Files.Read", "Files.Read.All", "offline_access"]
            )

        def spawn(*args, **kwargs):
            spawned.append(args)
            raise AssertionError("scope mismatch must stop before launching rclone")

        out, err = self._capture_run(post, spawn)
        self.assertEqual(out, "")
        self.assertIn("read-only policy", err)
        self.assertEqual(len(calls), 1)
        self.assertEqual(spawned, [])

    def test_onedrive_valid_description_selects_readonly_scope_environment(self):
        self._write_fake_rclone(
            "import json, os, sys\n"
            "sys.stdout.write(json.dumps({'access_token':'a','refresh_token':'r','token_type':'Bearer','expiry':'2030-01-01T00:00:00Z'}))\n"
        )
        seen = {}

        def post(_url, payload, timeout=15):
            if payload["action"] == "describe":
                return self._describe("onedrive")
            return {"state": "connected", "account_id": "acct"}

        def spawn(command, **kwargs):
            seen.update(command=command, env=kwargs["env"])
            self.assertEqual(command[1:], ["authorize", "onedrive"])
            self.assertEqual(
                kwargs["env"]["RCLONE_ONEDRIVE_ACCESS_SCOPES"],
                "Files.Read offline_access",
            )
            return self._spawn_fake(command, **kwargs)

        _out, err = self._capture_run(post, spawn)
        self.assertEqual(err, "")
        self.assertEqual(
            seen["env"]["RCLONE_ONEDRIVE_ACCESS_SCOPES"], "Files.Read offline_access"
        )

    def test_unsafe_dashboard_urls_are_rejected_before_network(self):
        for url in (
            "http://palimpsest.example",
            "https://user:pass@palimpsest.example",
            "https://palimpsest.example/path",
            "https://palimpsest.example?x=1",
            "https://palimpsest.example/#fragment",
            "https://palimpsest.example:99999",
        ):
            with self.subTest(url=url):
                posts = []
                out, err = self._capture_run(
                    lambda *a, _posts=posts, **k: _posts.append(a),
                    lambda *a, **k: None,
                    dashboard=url,
                )
                self.assertEqual(posts, [])
                self.assertEqual(out, "")
                self.assertTrue("HTTPS" in err or "invalid" in err)

    def test_bad_pairing_values_and_unknown_provider_never_start_authorization(self):
        spawned = []
        out, err = self._capture_run(
            lambda *_a, **_k: {"provider": "dropbox", "expires_in": 30, "scopes": []},
            lambda *a, **k: spawned.append(a),
        )
        self.assertEqual(out, "")
        self.assertIn("not supported", err)
        self.assertEqual(spawned, [])

        posts = []
        argv = self._argv()
        argv[argv.index("A" * 43)] = "bad\ncode"
        out, err = self._capture_run(
            lambda *a, **k: posts.append(a), lambda *a, **k: None, argv=argv
        )
        self.assertEqual(posts, [])
        self.assertNotIn("bad", err)
        self.assertIn("Pairing code is invalid", err)

    def test_pairing_code_prompt_is_hidden_and_used_for_both_requests(self):
        calls = []

        def post(_url, payload, timeout=15):
            calls.append(payload)
            if payload["action"] == "describe":
                return self._describe()
            return {"state": "connected", "account_id": "acct"}

        def spawn(command, **kwargs):
            return self._spawn_fake(command, **kwargs)

        argv = [
            "--dashboard",
            "https://palimpsest.example",
            "--pairing-id",
            "0123456789abcdef0123456789abcdef",
            "--rclone",
            str(self.fake_rclone),
        ]
        out, err = self._capture_run(
            post, spawn, argv=argv, getpass_fn=lambda prompt: "B" * 43
        )
        self.assertEqual(err, "")
        self.assertNotIn("B" * 43, out + err)
        self.assertEqual(calls[0]["code"], "B" * 43)
        self.assertEqual(calls[1]["code"], "B" * 43)

    def test_keyboard_interrupt_during_capture_kills_and_reaps_rclone(self):
        self._write_fake_rclone("import time\ntime.sleep(20)\n")
        processes = []
        homes = []

        def spawn(command, **kwargs):
            homes.append(Path(kwargs["cwd"]))
            proc = self._spawn_fake(command, **kwargs)
            processes.append(proc)
            return proc

        with patch.object(cli, "_capture_process", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                cli._authorize(
                    str(self.fake_rclone),
                    "google_drive",
                    {"PATH": "/usr/bin:/bin"},
                    time.monotonic() + 30,
                    popen_factory=spawn,
                )
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertFalse(homes[0].exists())

    def test_timeout_kills_and_reaps_rclone_without_completing_pairing(self):
        self._write_fake_rclone("import time\ntime.sleep(20)\n")
        calls = []
        processes = []

        def post(_url, payload, timeout=15):
            calls.append(payload)
            return self._describe(expires=1)

        def spawn(command, **kwargs):
            proc = self._spawn_fake(command, **kwargs)
            processes.append(proc)
            return proc

        out, err = self._capture_run(post, spawn)
        self.assertIn("timed out", err)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].poll())
        self.assertNotIn("secret", out + err)

    def test_nonzero_rclone_diagnostics_are_not_shown(self):
        self._write_fake_rclone(
            "import sys\nprint('token-secret')\nprint('refresh-secret', file=sys.stderr)\nsys.exit(1)\n"
        )
        out, err = self._capture_run(
            lambda _url, payload, timeout=15: self._describe()
            if payload["action"] == "describe"
            else {"state": "connected", "account_id": "x"},
            self._spawn_fake,
        )
        self.assertNotIn("token-secret", out + err)
        self.assertNotIn("refresh-secret", out + err)
        self.assertIn("did not complete", err)

    def test_credential_parser_requires_refreshable_bearer_json_and_rejects_duplicate_keys(
        self,
    ):
        with self.assertRaises(cli.SourceConnectError):
            cli._extract_credential(
                b'{"access_token":"a","refresh_token":"r","token_type":"Bearer","expiry":"2030-01-01T00:00:00"}',
                "google_drive",
            )
        with self.assertRaises(cli.SourceConnectError):
            cli._extract_credential(
                b'{"access_token":"a","access_token":"b","refresh_token":"r","token_type":"Bearer","expiry":"2030-01-01T00:00:00Z"}',
                "google_drive",
            )
        token = cli._extract_credential(
            b"NOTICE: authorization done\nPaste the following into your remote machine --->\n"
            b'{"access_token":"a","refresh_token":"r","token_type":"Bearer","expiry":"2030-01-01T00:00:00Z"}\n<---End paste\n',
            "google_drive",
        )
        self.assertEqual(json.loads(token)["refresh_token"], "r")

    def test_credential_parser_matches_backend_schema_scopes_and_token_limits(self):
        invalid = [
            {
                "access_token": "a",
                "refresh_token": "r",
                "token_type": "Bearer",
                "expiry": "2030-01-01T00:00:00Z",
                "extra": "x",
            },
            {
                "access_token": "é",
                "refresh_token": "r",
                "token_type": "Bearer",
                "expiry": "2030-01-01T00:00:00Z",
            },
            {
                "access_token": "a" * 4097,
                "refresh_token": "r",
                "token_type": "Bearer",
                "expiry": "2030-01-01T00:00:00Z",
            },
            {
                "access_token": "a",
                "refresh_token": "r",
                "token_type": "Bearer",
                "expiry": "2030-01-01T00:00:00Z",
                "scope": "https://www.googleapis.com/auth/drive",
            },
        ]
        for token in invalid:
            with self.subTest(token_fields=list(token)):
                with self.assertRaises(cli.SourceConnectError):
                    cli._extract_credential(json.dumps(token).encode(), "google_drive")

    def test_credential_parser_rejects_dual_or_null_scope_claims(self):
        cases = (
            (
                "google_drive",
                "drive.readonly",
                ["https://www.googleapis.com/auth/drive.readonly"],
                ["https://www.googleapis.com/auth/drive"],
            ),
            (
                "onedrive",
                "Files.Read offline_access",
                ["Files.Read", "offline_access"],
                ["Files.Read", "Files.Read.All", "offline_access"],
            ),
        )
        for provider, narrow, narrow_list, broad_list in cases:
            base = {
                "access_token": "a",
                "refresh_token": "r",
                "token_type": "Bearer",
                "expiry": "2030-01-01T00:00:00Z",
            }
            invalid_claims = (
                {"scope": narrow, "scopes": broad_list},
                {"scope": narrow, "scopes": narrow_list},
                {"scope": None, "scopes": broad_list},
                {"scope": None},
                {"scopes": []},
            )
            for claims in invalid_claims:
                with self.subTest(provider=provider, scope_claims=claims):
                    with self.assertRaises(cli.SourceConnectError):
                        cli._extract_credential(
                            json.dumps(base | claims).encode(), provider
                        )

    def test_windows_browser_environment_is_preserved_without_cloud_secrets(self):
        parent = {
            "SYSTEMROOT": "C:\\Windows",
            "WINDIR": "C:\\Windows",
            "COMSPEC": "C:\\Windows\\System32\\cmd.exe",
            "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            "SYSTEMDRIVE": "C:",
            "AWS_SECRET_ACCESS_KEY": "must-not-copy",
            "RCLONE_CONFIG_PASS": "must-not-copy",
        }
        env = cli._private_child_environment(self.temp.name, "onedrive", parent)
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE"):
            self.assertEqual(env[key], parent[key])
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("RCLONE_CONFIG_PASS", env)

    def test_credential_size_matches_server_8192_byte_limit(self):
        token = {
            "access_token": "a" * 4_000,
            "refresh_token": "r" * 4_000,
            "token_type": "Bearer",
            "expiry": "2030-01-01T00:00:00Z",
        }
        encoded = json.dumps(token, separators=(",", ":"))
        self.assertLessEqual(len(encoded.encode()), 8_192)
        self.assertEqual(
            json.loads(cli._extract_credential(encoded.encode(), "google_drive")), token
        )

        token["refresh_token"] += "x" * 200
        oversized = json.dumps(token, separators=(",", ":")).encode()
        self.assertGreater(len(oversized), 8_192)
        with self.assertRaises(cli.SourceConnectError):
            cli._extract_credential(oversized, "google_drive")

    def test_http_client_rejects_redirect_status_without_following_it(self):
        class Response:
            status = 302

        class Connection:
            def __init__(self, *args, **kwargs):
                self.requested = None
                self.closed = False
                self.response = Response()

            def request(self, method, path, **kwargs):
                self.requested = (method, path)
                self.headers = kwargs.get("headers", {})

            def getresponse(self):
                return self.response

            def close(self):
                self.closed = True

        connection = Connection()
        with patch.object(cli.http.client, "HTTPSConnection", return_value=connection):
            with self.assertRaises(cli.SourceConnectError):
                cli._post_json(
                    "https://dashboard.example" + cli.PAIRING_PATH,
                    {"action": "describe"},
                )
        self.assertEqual(connection.requested, ("POST", cli.PAIRING_PATH))
        self.assertEqual(connection.headers.get("X-Palimpsest-UI"), "1")
        self.assertTrue(connection.closed)

    def test_http_client_enforces_16k_request_and_response_limits(self):
        with patch.object(cli.http.client, "HTTPSConnection") as connection:
            with self.assertRaises(cli.SourceConnectError):
                cli._post_json(
                    "https://dashboard.example" + cli.PAIRING_PATH,
                    {"action": "complete", "credential_json": "x" * 20_000},
                )
            connection.assert_not_called()

        class Response:
            status = 200

            def read(self, limit):
                self.asserted_limit = limit
                return b"x" * limit

        class Connection:
            def __init__(self, *args, **kwargs):
                self.response = Response()

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return self.response

            def close(self):
                pass

        with patch.object(
            cli.http.client, "HTTPSConnection", return_value=Connection()
        ):
            with self.assertRaises(cli.SourceConnectError):
                cli._post_json(
                    "https://dashboard.example" + cli.PAIRING_PATH,
                    {"action": "describe"},
                )

    def _capture_run(
        self,
        post,
        spawn,
        dashboard="https://palimpsest.example",
        argv=None,
        getpass_fn=lambda _prompt: "A" * 43,
    ):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        stdout = StringIO()
        stderr = StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.run(
                self._argv(dashboard=dashboard) if argv is None else argv,
                post_json=post,
                popen_factory=spawn,
                parent_env={
                    "PATH": "/usr/bin:/bin",
                    "AWS_SECRET_ACCESS_KEY": "parent-secret",
                    "RCLONE_CONFIG_PASS": "parent-secret",
                },
                getpass_fn=getpass_fn,
            )
        self.assertIn(code, (0, 2))
        return stdout.getvalue(), stderr.getvalue()


if __name__ == "__main__":
    unittest.main()
