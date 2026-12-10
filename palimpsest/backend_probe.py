"""Check a canonically verified release in a disposable SQLite sandbox.

This is diagnostic only: it never inspects or modifies an existing authority and
never offers an apply operation. Supported only on Linux with unprivileged
Bubblewrap and distro /usr/bin/python3.
"""
from __future__ import annotations

import platform
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from palimpsest import updater

_DRIVER = r'''
import http.client, json, subprocess, sys, time
from pathlib import Path
assert not Path('/home').exists()
cmd = [sys.executable, '-I', '-S', '-c',
       "import runpy,sys;sys.path.insert(0,'/candidate');runpy.run_module('adapters.global_http',run_name='__main__')",
       '--db','/tmp/probe.sqlite3','--host','127.0.0.1','--port','15400',
       '--token','disposable-probe-token','--shutdown-timeout','1']
server = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if server.poll() is not None:
            raise SystemExit('Candidate exited before readiness')
        conn = http.client.HTTPConnection('127.0.0.1',15400,timeout=.3)
        try:
            conn.request('GET','/v1/health',headers={'Authorization':'Bearer disposable-probe-token'})
            response = conn.getresponse()
            payload = json.loads(response.read(1000000))
            if response.status == 200 and payload.get('engine') == 'Palimpsest':
                print('authenticated /v1/health HTTP 200; engine Palimpsest')
                break
        except OSError:
            time.sleep(.05)
        finally:
            conn.close()
    else:
        raise SystemExit('Candidate did not become healthy')
finally:
    if server.poll() is None:
        server.terminate()
    try:
        server.wait(timeout=2)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=2)
'''


def _require_supported_runtime() -> None:
    if platform.system() != "Linux":
        raise updater.UpdateError("Backend protocol checks currently require Linux.")
    if not shutil.which("bwrap") or not Path("/usr/bin/python3").is_file():
        raise updater.UpdateError(
            "Backend protocol checks require working unprivileged Bubblewrap and /usr/bin/python3."
        )


def check_backend_release(cache_dir: Path, version: str = "0.17.0") -> dict:
    """Check a named immutable canonical release; diagnostic only, never apply."""
    _require_supported_runtime()
    updater._fetch_repository()
    release = updater._fetch_release_by_tag(version)
    assets = updater._select_assets(
        updater._http_json(
            f"{updater.API_ROOT}/repos/{updater.REPOSITORY}/releases/{release.id}/assets"
            f"?per_page={updater.MAX_ASSETS}"
        ), release
    )
    # No candidate process is launched until canonical staging has fully verified.
    staged = updater._stage_release(release, assets, Path(cache_dir), rollback=False)
    with tempfile.TemporaryDirectory(prefix="palimpsest-backend-check-") as temporary:
        wheel_tree = Path(temporary) / "candidate"
        wheel_tree.mkdir(mode=0o700)
        with zipfile.ZipFile(staged.path) as archive:
            archive.extractall(wheel_tree)
        command = [
            shutil.which("bwrap"), "--unshare-all", "--die-with-parent", "--new-session",
            "--clearenv", "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp", "--ro-bind", str(wheel_tree), "/candidate",
            "--setenv", "HOME", "/tmp", "--chdir", "/tmp", "/usr/bin/python3",
            "-I", "-S", "-c", _DRIVER,
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        if result.returncode:
            raise updater.UpdateError("The verified backend candidate failed its isolated protocol check.")
        return {
            "ok": True,
            "check_only": True,
            "version": release.version,
            "sha256": staged.sha256,
            "protocol": result.stdout.strip(),
        }
