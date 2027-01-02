"""Crash and retry the real local setup entry point in a disposable profile."""

import json
import os
import subprocess
import sys

from palimpsest import client_setup_common as common
from tests import test_setup_cli as setup

STOP = """
import os, sys
from pathlib import Path
from palimpsest import client_setup_common as common, setup_cli
phase = sys.argv.pop(1)
config = Path(sys.argv[sys.argv.index('--config') + 1])
original = common.atomic

def stop(path, text):
    if path == config and phase == 'before':
        os._exit(81)
    original(path, text)
    if path == config and phase == 'after':
        os._exit(82)

common.atomic = stop
raise SystemExit(setup_cli.main())
"""


class ProcessRecovery(setup.SetupCase):
    def invoke(self, phase=None, workspace="project", expected=0):
        args = list(self.install_args(None))
        args[-1] = workspace
        mode = ["-c", STOP, phase] if phase else ["-m", "palimpsest.setup_cli"]
        proc = subprocess.run(
            [sys.executable, "-B", *mode, *args],
            cwd=setup.ROOT,
            timeout=30,
            env={
                key: os.environ[key]
                for key in ("HOME", "XDG_STATE_HOME", "PATH", "TMPDIR", "LANG")
                if key in os.environ
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        if not phase:
            return json.loads(proc.stdout)

    def recover(self, phase, code):
        old = setup.RepairTests.legacy_install(self)
        self.invoke(phase, expected=code)
        receipt = common._receipt(self.config)
        self.assertIn("pending", json.loads(receipt.read_text()))
        active = self.state.read_bytes()
        data = json.loads(self.config.read_text())
        self.assertEqual(data["mcpServers"]["palimpsest"] == old, phase == "before")
        data["theme"] = "light"
        self.config.write_text(json.dumps(data))
        before = self.config.read_bytes(), receipt.read_bytes(), active
        self.invoke(workspace="different", expected=1)
        self.assertEqual(
            before,
            (self.config.read_bytes(), receipt.read_bytes(), self.state.read_bytes()),
        )
        result = self.invoke()
        self.assertTrue(result["ok"])
        self.assertEqual(result["command"], [str(self.state), *old["args"][1:]])
        self.assertEqual(json.loads(self.config.read_text())["theme"], "light")
        self.assertNotIn("pending", json.loads(receipt.read_text()))
        stable = self.config.read_bytes(), receipt.read_bytes(), self.state.read_bytes()
        self.invoke(workspace="different", expected=1)
        self.invoke()
        self.assertEqual(
            stable,
            (self.config.read_bytes(), receipt.read_bytes(), self.state.read_bytes()),
        )
        self.assertEqual(self.state.read_bytes(), active)
        self.assertFalse(self.db.exists())

    def test_exit_before_config_replace(self):
        self.recover("before", 81)

    def test_exit_after_config_replace(self):
        self.recover("after", 82)
