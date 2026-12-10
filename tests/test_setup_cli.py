"""Setup CLI: explicit backend selection, launcher state, repair and diagnostics.

These tests use disposable launch runtimes (a python-shebang console script in
a fresh directory, exactly the shape a virtual environment installs) and a
throwaway authority HTTP fixture. They never touch a real client configuration,
a real database or a real OpenSearch cluster.
"""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from palimpsest import client_setup, launcher, setup_cli
from palimpsest import client_setup_common as common

ROOT = Path(__file__).resolve().parents[1]
# Captured before any test patches sys.executable to a disposable runtime.
REAL_PYTHON = sys.executable
MCP_AVAILABLE = (
    __import__("importlib.util", fromlist=["util"]).find_spec("mcp") is not None
)
PINNED_MCP = False
if MCP_AVAILABLE:
    try:
        _installed = __import__("importlib.metadata", fromlist=["metadata"]).version(
            "mcp"
        )
        _parts = tuple(int(piece) for piece in _installed.split(".")[:2])
        PINNED_MCP = (1, 12) <= _parts < (2,)
    except Exception:
        PINNED_MCP = False

# A disposable stdio runtime: it completes the MCP initialize handshake the
# launcher contract requires, without depending on the ambient MCP SDK.
FIXTURE_SERVER = """
import json, sys

if '--db' in sys.argv[1:]:
    open(sys.argv[sys.argv.index('--db') + 1], 'a').close()


def reply(ident, result):
    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': ident, 'result': result}) + chr(10))
    sys.stdout.flush()


for line in sys.stdin:
    try:
        message = json.loads(line)
    except ValueError:
        continue
    method = message.get('method')
    if method == 'initialize':
        reply(message.get('id'), {'protocolVersion': '2024-11-05', 'capabilities': {},
                                  'serverInfo': {'name': 'fixture', 'version': '1'}})
    elif method == 'tools/list':
        reply(message.get('id'), {'tools': [{'name': 'code_task_context'}]})
    elif method == 'tools/call':
        reply(message.get('id'), {'isError': False, 'content': [],
                                  'structuredContent': {'status': 'ok'}})
"""
REAL_ADAPTER = (
    "import sys\n"
    f"sys.path.insert(0, {str(ROOT)!r})\n"
    "from adapters.palimpsest_mcp import main\n"
    "raise SystemExit(main())\n"
)


def runtime(
    directory, *, body=None, real=False, mcp_version="1.13.0", distribution=True
):
    """Create a disposable runtime venv answering ``-m adapters.palimpsest_mcp``.

    The launcher execs ``<prefix>/bin/python -I -X utf8 -m adapters.palimpsest_mcp``,
    so a fixture runtime is a venv-shaped directory whose site-packages carries the
    stand-in module rather than a wrapper script.
    """
    prefix = Path(directory)
    bin_dir = prefix / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    python = bin_dir / "python"
    if not python.exists():
        python.symlink_to(REAL_PYTHON)
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    (prefix / "pyvenv.cfg").write_text(
        "include-system-site-packages = false\n"
        f"executable = {REAL_PYTHON}\n"
        f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n"
    )
    site_packages = prefix / "lib" / version / "site-packages"
    module = site_packages / "adapters" / "palimpsest_mcp.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    (module.parent / "__init__.py").write_text("")
    module.write_text(
        body if body is not None else (REAL_ADAPTER if real else FIXTURE_SERVER)
    )
    if distribution:
        info = site_packages / "palimpsest_memory-0.17.0.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: palimpsest-memory\nVersion: 0.17.0\n"
            'Requires-Dist: mcp>=1.12,<2; extra == "mcp"\n\nfixture\n'
        )
        (info / "top_level.txt").write_text("adapters\n")
    if mcp_version:
        sdk = site_packages / f"mcp-{mcp_version}.dist-info"
        sdk.mkdir(parents=True, exist_ok=True)
        (sdk / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: mcp\nVersion: {mcp_version}\n"
        )
        (sdk / "top_level.txt").write_text("mcp\n")
    return {"python": python, "module": module, "site_packages": site_packages}


@contextlib.contextmanager
def authority_environment(**values):
    """Run with exactly these authority-related variables in the environment.

    Ambient ``PALIMPSEST_OPENSEARCH_AUTHORITY_*``/``REMOTE_GPU_EMBEDDING_*``
    keys are removed first, then ``values`` are applied, so a test states the
    whole authority configuration instead of inheriting it from the runner.
    """
    scrubbed = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("PALIMPSEST_OPENSEARCH_AUTHORITY_", "REMOTE_GPU_EMBEDDING_")
        )
    }
    scrubbed.update(values)
    with patch.dict(os.environ, scrubbed, clear=True):
        yield


class SetupCase(unittest.TestCase):
    def pinned_mcp(self):
        """Simulate a candidate runtime whose own environment pins mcp 1.x.

        The dependency check runs inside the candidate interpreter, so this is
        the same seam a real ``mcp>=1.12,<2`` install exercises.
        """
        patcher = patch.object(common, "_MCP_CHECK", 'print("1.13.0")')
        patcher.start()
        self.addCleanup(patcher.stop)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state" / "palimpsest" / "mcp-stdio"
        self.config = self.home / ".claude.json"
        self.db = self.root / "data" / "memory.sqlite3"
        # Doctor treats any non-empty ambient authority setting as configured, so
        # these tests must not inherit a CI environment that exports them.
        ambient = {
            key: os.environ.pop(key)
            for key in list(os.environ)
            if key.startswith(
                ("PALIMPSEST_OPENSEARCH_AUTHORITY_", "REMOTE_GPU_EMBEDDING_")
            )
        }
        self.addCleanup(os.environ.update, ambient)
        environment = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_STATE_HOME": str(self.root / "state"),
                "PALIMPSEST_MCP_LAUNCHER_STATE": "",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def cli(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = setup_cli.main(list(argv))
        return code, json.loads(output.getvalue())

    def install_args(self, runtime_dir, *extra):
        return (
            "local",
            "--client",
            "claude",
            "--config",
            str(self.config),
            "--db",
            str(self.db),
            "--namespace",
            "team/default",
            "--workspace",
            "project",
            *extra,
        )

    def use_runtime(self, runtime_dir):
        if isinstance(runtime_dir, dict):
            runtime_dir = Path(runtime_dir["python"]).parents[1]
        patcher = patch.object(
            sys, "executable", str(Path(runtime_dir) / "bin" / "python")
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class LocalSetupTests(SetupCase):
    def test_local_install_writes_absolute_launcher_and_keeps_other_keys(self):
        self.config.write_text(json.dumps({"theme": "dark", "other": 42}))
        self.use_runtime(runtime(self.root / "runtime"))
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 0, payload)
        data = json.loads(self.config.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["other"], 42)
        argv = data["mcpServers"]["palimpsest"]["args"]
        self.assertEqual(data["mcpServers"]["palimpsest"]["command"], str(self.state))
        self.assertEqual(
            argv,
            [
                "--db",
                str(self.db),
                "--namespace",
                "team/default",
                "--workspace",
                "project",
            ],
        )
        self.assertTrue(Path(data["mcpServers"]["palimpsest"]["command"]).is_absolute())
        self.assertTrue(payload["launcher_managed"])

    def test_launcher_state_is_executable_owner_only_and_schema_versioned(self):
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        mode = self.state.stat().st_mode & 0o777
        self.assertEqual(mode & 0o022, 0)  # never writable by group or others
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assertTrue(mode & stat.S_IXUSR)
        text = self.state.read_text()
        self.assertIn(f"# schema: {common.LAUNCHER_SCHEMA}", text)
        self.assertEqual(common.state_schema(text.encode()), common.LAUNCHER_SCHEMA)
        self.assertNotIn("palimpsest-setup local", text)

    def test_rerun_is_idempotent_and_keeps_database_and_scope(self):
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        first = self.config.read_bytes()
        receipt = Path(str(self.config) + ".palimpsest-install.json").read_bytes()
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 0, payload)
        self.assertEqual(self.config.read_bytes(), first)
        self.assertEqual(
            Path(str(self.config) + ".palimpsest-install.json").read_bytes(), receipt
        )

    def test_relative_database_path_is_refused_and_nothing_is_written(self):
        self.use_runtime(runtime(self.root / "runtime"))
        code, payload = self.cli(
            "local",
            "--client",
            "claude",
            "--config",
            str(self.config),
            "--db",
            "relative/memory.sqlite3",
        )
        self.assertEqual(code, 2)
        self.assertIn("absolute", payload["error"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.state.exists())

    def test_foreign_entry_fails_closed_without_force(self):
        self.config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "palimpsest": {
                            "command": "/somewhere/else",
                            "args": [],
                            "type": "stdio",
                        }
                    }
                }
            )
        )
        self.use_runtime(runtime(self.root / "runtime"))
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 1)
        self.assertIn("differs or is not managed", payload["error"])
        self.assertIn("somewhere/else", self.config.read_text())

    def test_probe_completes_the_launcher_handshake_on_disposable_storage(self):
        self.pinned_mcp()
        self.use_runtime(runtime(self.root / "runtime"))
        code, payload = self.cli(*self.install_args(None, "--probe"))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["readiness"]["initialize_ok"])
        self.assertTrue(self.db.exists())

    @unittest.skipUnless(
        PINNED_MCP, "the pinned mcp>=1.12,<2 SDK is not installed here"
    )
    def test_probe_initializes_the_real_mcp_adapter_over_stdio(self):
        """The installed interpreter is the candidate: real adapter, real SDK."""
        try:
            launcher.preflight(Path(sys.prefix))
        except launcher.LauncherError:
            self.skipTest("the test interpreter is not an installed palimpsest venv")
        code, payload = self.cli(*self.install_args(None, "--probe"))
        self.assertEqual(code, 0, payload)
        self.assertEqual(
            launcher.read_state(self.state)["target"],
            str(Path(sys.prefix) / "bin" / "python"),
        )
        self.assertTrue(payload["readiness"]["initialize_ok"])
        self.assertTrue(payload["readiness"]["health_ok"])
        self.assertGreater(payload["readiness"]["tool_count"], 0)


class RepairTests(SetupCase):
    def setUp(self):
        super().setUp()
        self.pinned_mcp()

    def legacy_install(self, client="claude"):
        """Write what the previous installer wrote: a direct absolute argv."""
        argv = [
            sys.executable,
            str(ROOT / "adapters" / "palimpsest_mcp.py"),
            "--db",
            str(self.db),
            "--namespace",
            "team/default",
            "--workspace",
            "project",
        ]
        entry = {"command": argv[0], "args": argv[1:], "type": "stdio"}
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(
            json.dumps({"theme": "dark", "mcpServers": {"palimpsest": entry}})
        )
        Path(str(self.config) + ".palimpsest-install.json").write_text(
            json.dumps(
                {"version": 1, "client": client, "owned": entry, "created_map": False}
            )
        )
        return entry

    def test_receipt_guarded_legacy_argv_migration_preserves_operator_flags(self):
        legacy = self.legacy_install()
        self.use_runtime(runtime(self.root / "runtime"))
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 0, payload)
        entry = json.loads(self.config.read_text())["mcpServers"]["palimpsest"]
        self.assertEqual(entry["command"], str(self.state))
        self.assertEqual(entry["args"], legacy["args"][1:])
        self.assertEqual(json.loads(self.config.read_text())["theme"], "dark")
        receipt = json.loads(
            Path(str(self.config) + ".palimpsest-install.json").read_text()
        )
        self.assertEqual(receipt["owned"], entry)
        self.assertEqual(receipt["version"], 1)

    def test_edited_legacy_entry_refuses_migration(self):
        self.legacy_install()
        data = json.loads(self.config.read_text())
        data["mcpServers"]["palimpsest"]["args"][1] = str(self.root / "other.sqlite3")
        self.config.write_text(json.dumps(data))
        self.use_runtime(runtime(self.root / "runtime"))
        before = self.config.read_bytes()
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 1)
        self.assertIn("changed", payload["error"])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.state.exists())

    def test_migration_fails_before_change_when_candidate_cannot_be_probed(self):
        self.pinned_mcp()
        self.legacy_install()
        broken = runtime(self.root / "broken")
        broken["module"].write_text("raise SystemExit(3)\n")
        self.use_runtime(self.root / "broken")
        before = self.config.read_bytes()
        code, payload = self.cli(*self.install_args(None, "--probe"))
        self.assertEqual(code, 1)
        self.assertIn("runtime", payload["error"])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.state.exists())

    def test_uninstall_works_for_legacy_and_updated_receipts(self):
        self.legacy_install()
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        client_setup.uninstall("claude", path=self.config)
        self.assertNotIn("palimpsest", self.config.read_text())
        self.assertEqual(json.loads(self.config.read_text())["theme"], "dark")
        self.assertFalse(Path(str(self.config) + ".palimpsest-install.json").exists())

    def test_uninstall_refuses_entry_edited_after_migration(self):
        self.legacy_install()
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        data = json.loads(self.config.read_text())
        data["mcpServers"]["palimpsest"]["args"][-1] = "other"
        self.config.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            client_setup.uninstall("claude", path=self.config)

    def test_two_runtimes_switch_without_rewriting_config(self):
        first = runtime(self.root / "runtime-a")
        second = runtime(self.root / "runtime-b")
        self.use_runtime(self.root / "runtime-a")
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 0, payload)
        installed = self.config.read_bytes()
        self.assertIn(str(first["python"]), self.state.read_text())
        self.use_runtime(self.root / "runtime-b")
        code, payload = self.cli(*self.install_args(None))
        self.assertEqual(code, 0, payload)
        self.assertEqual(self.config.read_bytes(), installed)
        self.assertIn(str(second["python"]), self.state.read_text())
        self.assertTrue(self.state.with_name(self.state.name + ".previous").exists())

    def test_repair_retargets_state_only_after_a_successful_handshake(self):
        self.pinned_mcp()
        runtime(self.root / "runtime-a")
        runtime_b = runtime(self.root / "runtime-b")
        self.use_runtime(self.root / "runtime-a")
        self.cli(*self.install_args(None))
        config = self.config.read_bytes()
        self.use_runtime(self.root / "runtime-b")
        code, payload = self.cli("repair", "--state", str(self.state))
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["launcher"]["rewritten"])
        self.assertIn(str(runtime_b["python"]), self.state.read_text())
        self.assertEqual(self.config.read_bytes(), config)
        self.assertFalse(self.db.exists())  # probe used disposable storage only

    def test_repair_refuses_when_the_candidate_reports_wrong_mcp_major(self):
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        before = self.state.read_bytes()
        with patch.object(common, "_MCP_CHECK", 'print("2.0.0")'):
            probe = common.probe_runtime(common.target(), 10)
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["reason"], "unsupported_mcp_dependency")
        self.assertEqual(probe["mcp_version"], "2.0.0")
        self.assertEqual(self.state.read_bytes(), before)

    def test_repair_refuses_when_the_mcp_package_is_absent(self):
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        before = self.state.read_bytes()
        with patch.object(common, "_MCP_CHECK", "raise SystemExit(3)"):
            code, payload = self.cli("repair", "--state", str(self.state))
        self.assertEqual(code, 1)
        self.assertEqual(payload["probe"]["reason"], "mcp_dependency_missing")
        self.assertEqual(self.state.read_bytes(), before)

    def test_repair_distinguishes_early_exit_timeout_and_invalid_handshake(self):
        self.pinned_mcp()
        self.use_runtime(runtime(self.root / "runtime"))
        self.cli(*self.install_args(None))
        before = self.state.read_bytes()
        cases = {
            "runtime_exited": "raise SystemExit(9)\n",
            "handshake_timeout": "import time\ntime.sleep(30)\n",
            "invalid_handshake": (
                "import json, sys\n"
                'sys.stdout.write(json.dumps({"jsonrpc": "2.0", '
                '"id": 1, "result": {}}) + chr(10))\n'
                "sys.stdout.flush()\n"
                "import time\ntime.sleep(30)\n"
            ),
        }
        for reason, body in cases.items():
            with self.subTest(reason=reason):
                target = self.root / ("bad-" + reason)
                python = runtime(target, body=body)["python"]
                probe = common.probe_runtime([str(python)], 2)
                self.assertFalse(probe["ok"])
                self.assertEqual(probe["reason"], reason)
                self.assertEqual(self.state.read_bytes(), before)

    def test_repair_refuses_unsupported_state_schema(self):
        self.pinned_mcp()
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("#!/bin/sh\n# schema: 99\nexec /bin/true\n")
        code, payload = self.cli("repair", "--state", str(self.state))
        self.assertEqual(code, 1)
        self.assertIn("unsupported launcher state schema", payload["error"])

    def test_repair_refuses_to_replace_a_foreign_file(self):
        self.pinned_mcp()
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("#!/bin/sh\n# not palimpsest\n")
        code, payload = self.cli("repair", "--state", str(self.state))
        self.assertEqual(code, 1)
        self.assertIn("not owned by this tool", payload["error"])
        self.assertIn("not palimpsest", self.state.read_text())

    def test_rollback_restores_the_previous_target(self):
        self.pinned_mcp()
        self.use_runtime(runtime(self.root / "runtime-a"))
        self.cli(*self.install_args(None))
        self.use_runtime(runtime(self.root / "runtime-b"))
        self.cli("repair", "--state", str(self.state))
        code, payload = self.cli("repair", "--state", str(self.state), "--rollback")
        self.assertEqual(code, 0, payload)
        self.assertIn("runtime-a", self.state.read_text())

    def test_slow_probe_cannot_overwrite_a_newer_target(self):
        self.use_runtime(runtime(self.root / "runtime-a"))
        self.cli(*self.install_args(None))
        stale = self.state.read_bytes()
        self.use_runtime(runtime(self.root / "runtime-b"))
        common.write_launcher(self.state)
        current = self.state.read_bytes()
        with self.assertRaises(ValueError) as caught:
            common.write_launcher(self.state, probe=False, expect=stale)
        self.assertIn("changed during verification", str(caught.exception))
        self.assertEqual(self.state.read_bytes(), current)

    def test_launcher_reports_one_actionable_line_and_empty_stdout(self):
        self.pinned_mcp()
        runtime_a = runtime(self.root / "runtime-a")
        self.use_runtime(self.root / "runtime-a")
        self.cli(*self.install_args(None))
        runtime_a["python"].unlink()
        result = subprocess.run(
            [str(self.state), "--db", str(self.db)],
            capture_output=True,
            text=True,
            timeout=20,
            env={"PATH": "/nonexistent", "HOME": str(self.home)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn("palimpsest repair --state", lines[0])
        self.assertIn(str(self.state), lines[0])
        self.assertIn("is missing or not executable", lines[0])

    def test_doctor_withholds_candidate_stderr(self):
        runtime_a = runtime(self.root / "runtime-a")
        self.use_runtime(self.root / "runtime-a")
        self.cli(*self.install_args(None))
        runtime_a["module"].write_text(
            "import sys\n"
            'sys.stderr.write("SECRET-TOKEN-abc123\\n")\n'
            "raise SystemExit(4)\n"
        )
        code, payload = self.cli(
            "doctor", "--client", "claude", "--config", str(self.config), "--probe"
        )
        self.assertEqual(code, 1)
        self.assertNotIn("SECRET-TOKEN", json.dumps(payload))


class SelectionTests(SetupCase):
    def test_missing_subcommand_never_guesses_a_backend(self):
        code, payload = self.cli()
        self.assertEqual(code, 2)
        self.assertIn("never guesses a backend", payload["error"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.db.exists())
        self.assertFalse(self.state.exists())

    def test_connect_requires_endpoint_and_credentials(self):
        code, payload = self.cli(
            "connect",
            "--namespace",
            "ns",
            "--workspace",
            "ws",
            "--read-token-file",
            str(self.root / "missing-token"),
        )
        self.assertEqual(code, 2)
        self.assertIn("falls back", payload["error"])
        code, payload = self.cli(
            "connect",
            "--endpoint",
            "http://127.0.0.1:15999/mcp",
            "--namespace",
            "ns",
            "--workspace",
            "ws",
        )
        self.assertEqual(code, 2)
        self.assertIn("read credential", payload["error"])

    def test_connect_refuses_a_non_loopback_endpoint(self):
        token = self.root / "read.token"
        token.write_text("r" * 40)
        token.chmod(0o600)
        code, payload = self.cli(
            "connect",
            "--endpoint",
            "http://example.test:15301/mcp",
            "--namespace",
            "ns",
            "--workspace",
            "ws",
            "--read-token-file",
            str(token),
        )
        self.assertEqual(code, 1)
        self.assertIn("loopback", payload["error"])

    def test_connect_succeeds_against_a_disposable_authority(self):
        server, token = authority_fixture()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token_file = self.root / "read.token"
        token_file.write_text(token)
        token_file.chmod(0o600)
        write_file = self.root / "write.token"
        write_file.write_text(token + "w")
        write_file.chmod(0o600)
        code, payload = self.cli(
            "connect",
            "--endpoint",
            server_url(server),
            "--namespace",
            "team/default",
            "--workspace",
            "project",
            "--read-token-file",
            str(token_file),
            "--write-token-file",
            str(write_file),
        )
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["probe"]["read_ok"])
        self.assertTrue(payload["probe"]["write_ok"])
        self.assertNotIn(token, json.dumps(payload))

    def test_connect_refuses_wrong_scope_without_fallback(self):
        server, token = authority_fixture()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token_file = self.root / "read.token"
        token_file.write_text(token)
        token_file.chmod(0o600)
        code, payload = self.cli(
            "connect",
            "--endpoint",
            server_url(server),
            "--namespace",
            "other",
            "--workspace",
            "project",
            "--read-token-file",
            str(token_file),
        )
        self.assertEqual(code, 1)
        self.assertIn("authority scope", payload["error"])


class CreateAuthorityTests(SetupCase):
    def plan(self, *extra, url="http://127.0.0.1:19200"):
        return self.cli(
            "create-opensearch",
            "--url",
            url,
            "--index",
            "palimpsest-authority-setup-test",
            "--dimension",
            "8",
            "--embedding-url",
            "http://127.0.0.1:18080/v1",
            "--embedding-model",
            "fixture-model",
            "--namespace",
            "team/default",
            "--workspace",
            "project",
            "--auth-mode",
            "none",
            *extra,
        )

    def test_plan_is_default_and_creates_nothing(self):
        code, payload = self.plan()
        self.assertEqual(code, 0, payload)
        self.assertFalse(payload["authority_created"])
        self.assertTrue(payload["apply_required"])
        self.assertIn("--initialize-authority", payload["initialize_command"])
        self.assertIn("--storage-backend", payload["serve_command"])
        self.assertFalse(self.state.exists())

    def test_missing_required_flags_are_refused(self):
        code, payload = self.cli("create-opensearch", "--url", "http://127.0.0.1:19200")
        self.assertEqual(code, 2)
        self.assertIn("--index", payload["error"])

    def test_shipped_contract_rejects_a_remote_unauthenticated_origin(self):
        code, payload = self.cli(
            "create-opensearch",
            "--url",
            "http://192.0.2.10:9200",
            "--index",
            "palimpsest-authority-setup-test",
            "--dimension",
            "8",
            "--embedding-url",
            "https://embeddings.example.test/v1",
            "--embedding-model",
            "fixture-model",
            "--auth-mode",
            "none",
            "--allow-remote",
            "--allow-remote-authority",
        )
        self.assertEqual(code, 2)
        self.assertIn("shipped authority contract", payload["error"])

    def test_remote_initialization_needs_explicit_acknowledgement(self):
        code, payload = self.cli(
            "create-opensearch",
            "--url",
            "http://192.0.2.10:9200",
            "--index",
            "palimpsest-authority-setup-test",
            "--dimension",
            "8",
            "--embedding-url",
            "https://embeddings.example.test/v1",
            "--embedding-model",
            "fixture-model",
            "--auth-mode",
            "none",
            "--allow-remote",
        )
        self.assertEqual(code, 2)
        self.assertIn("allow-remote-authority", payload["error"])

    def test_environment_file_is_owner_only_and_never_contains_secrets(self):
        secret = "sk-live-should-never-be-written"
        target = self.root / "authority.env"
        with patch.dict(
            os.environ, {"PALIMPSEST_OPENSEARCH_AUTHORITY_API_KEY": secret}
        ):
            code, payload = self.plan(
                "--env-file", str(target), "--auth-mode", "bearer"
            )
        self.assertEqual(code, 0, payload)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        text = target.read_text()
        self.assertNotIn(secret, text)
        self.assertIn("export PALIMPSEST_OPENSEARCH_AUTHORITY_INDEX=", text)

    def test_existing_environment_file_needs_force(self):
        target = self.root / "authority.env"
        target.write_text("operator content\n")
        code, payload = self.plan("--env-file", str(target))
        self.assertEqual(code, 2)
        self.assertIn("refusing to replace", payload["error"])
        self.assertEqual(target.read_text(), "operator content\n")


class DoctorTests(SetupCase):
    def test_doctor_is_actionable_on_a_fresh_machine(self):
        code, payload = self.cli("doctor")
        self.assertEqual(code, 0)
        states = {check["id"]: check["state"] for check in payload["checks"]}
        self.assertEqual(states["sqlite:database"], "missing")
        self.assertEqual(states["launcher:state"], "missing")
        self.assertEqual(states["authority:environment"], "missing")
        self.assertTrue(payload["actions"])
        self.assertTrue(
            any("palimpsest-setup local" in action for action in payload["actions"])
        )

    def test_doctor_flags_a_broken_launcher_state(self):
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("#!/bin/sh\n# schema: 7\n")
        code, payload = self.cli("doctor")
        self.assertEqual(code, 1)
        launcher = next(c for c in payload["checks"] if c["id"] == "launcher:state")
        self.assertEqual(launcher["state"], "error")

    def test_doctor_ignores_empty_valued_authority_environment(self):
        """An exported-but-empty variable is not configuration.

        Discovery imports every test module up front, and
        ``tests/test_context_packet_injection_gate`` exports
        ``REMOTE_GPU_EMBEDDING_URL=''`` at import time. That ambient key used to
        make a fresh-machine doctor exit 1 with an authority error.
        """
        with authority_environment(
            REMOTE_GPU_EMBEDDING_URL="",
            PALIMPSEST_OPENSEARCH_AUTHORITY_OPERATIONAL="",
            PALIMPSEST_OPENSEARCH_AUTHORITY_URL="   ",
        ):
            code, payload = self.cli("doctor")
        self.assertEqual(code, 0, payload)
        check = next(
            item for item in payload["checks"] if item["id"] == "authority:environment"
        )
        self.assertEqual(check["state"], "missing")
        self.assertNotIn("settings", check)

    def test_doctor_keeps_actionable_errors_for_partial_configuration(self):
        """A non-empty partial configuration is still an error with an action."""
        with authority_environment(REMOTE_GPU_EMBEDDING_MODEL="embedding-model"):
            code, payload = self.cli("doctor")
        self.assertEqual(code, 1)
        check = next(
            item for item in payload["checks"] if item["id"] == "authority:environment"
        )
        self.assertEqual(check["state"], "error")
        self.assertEqual(check["settings"], ["REMOTE_GPU_EMBEDDING_MODEL"])
        self.assertIn("embedding endpoint and model", check["detail"])
        self.assertIn("nothing falls back to SQLite", check["action"])


def authority_fixture():
    """Minimal authenticated authority MCP endpoint for the connect probe."""
    token = "r" * 40
    write_token = token + "w"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # keep test output clean
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            authorization = self.headers.get("Authorization", "")
            if not authorization.startswith("Bearer "):
                self.send_response(401)
                self.end_headers()
                return
            role = {token: "read", write_token: "write"}.get(authorization[7:])
            if role is None:
                self.send_response(401)
                self.end_headers()
                return
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "isError": False,
                        "structuredContent": {
                            "status": "ok",
                            "engine": "Palimpsest",
                            "memory_backend": "opensearch",
                            "authoritative": True,
                            "namespace": "team/default",
                            "workspace": "project",
                            "embedding_dimension": 8,
                            "credential_role": role,
                            "schema": "palimpsest-authority-v1",
                        },
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, token


def server_url(server):
    return f"http://127.0.0.1:{server.server_address[1]}/mcp"


if __name__ == "__main__":
    unittest.main()
