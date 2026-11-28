"""Foreground provider login jobs stop after expiry or server death."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from palimpsest.owned_process import spawn_owned_command

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'posix', 'POSIX process groups required')
class OwnedProcessTests(unittest.TestCase):
    def wait_file(self, path):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                return int(path.read_text())
            except (FileNotFoundError, ValueError):
                pass
            time.sleep(0.01)
        self.fail('command did not start')

    def assert_stopped(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            # Once killed, orphan reaping belongs to the service manager/init.
            if sys.platform.startswith('linux'):
                stat = Path(f'/proc/{pid}/stat')
                try:
                    if stat.read_text().split(') ', 1)[1].startswith('Z '):
                        return
                except (FileNotFoundError, ProcessLookupError):
                    return
            time.sleep(0.01)
        self.fail('provider command still running')

    def command(self, marker):
        return [sys.executable, '-I', '-c',
                'import os,sys,time; from pathlib import Path; '
                'Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)', str(marker)]

    def test_expired_job_stops_without_a_browser_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'command.pid'
            process = spawn_owned_command(self.command(marker), timeout=1)
            try:
                pid = self.wait_file(marker)
                process.wait(timeout=3)
                self.assertEqual(process.returncode, -signal.SIGKILL)
                self.assert_stopped(pid)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()

    def test_killed_server_does_not_leave_a_live_login_job(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'command.pid'
            wrapper_file = Path(directory) / 'wrapper.pid'
            parent = subprocess.Popen([
                sys.executable, '-c',
                'import json,sys,time; from pathlib import Path; '
                'from palimpsest.owned_process import spawn_owned_command; '
                'p=spawn_owned_command(json.loads(sys.argv[1]),timeout=60); '
                'Path(sys.argv[2]).write_text(str(p.pid)); time.sleep(60)',
                json.dumps(self.command(marker)), str(wrapper_file),
            ], cwd=ROOT)
            try:
                wrapper = self.wait_file(wrapper_file)
                pid = self.wait_file(marker)
                parent.kill()
                parent.wait(timeout=3)
                self.assert_stopped(wrapper)
                self.assert_stopped(pid)
            finally:
                if parent.poll() is None:
                    parent.kill()
                parent.wait()
                if wrapper_file.exists():
                    try:
                        os.killpg(int(wrapper_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_success_preserves_output_and_exit_status(self):
        process = spawn_owned_command(
            [sys.executable, '-I', '-c', 'print("device result"); raise SystemExit(7)'],
            timeout=3, stdout=subprocess.PIPE,
        )
        stdout, _ = process.communicate(timeout=3)
        self.assertEqual(process.returncode, 7)
        self.assertEqual(stdout, b'device result\n')
