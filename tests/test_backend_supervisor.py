"""Regression contract for the private SQLite backend supervisor."""
from __future__ import annotations

import fcntl
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest import backend_supervisor as managed
from palimpsest import operator_mode, recovery_drill

requires_bwrap = unittest.skipUnless(
    os.environ.get("PALIMPSEST_RUN_BACKEND_SUPERVISOR") == "1", "requires unprivileged Bubblewrap",
)
actor = SimpleNamespace(agent="fixture", deployment="local", workspace="global")
_DESCENDANT = """
import subprocess, sys
p = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c',
    'import fcntl, time; f = open("/authority/descendant.lock", "w"); '
    'fcntl.flock(f, fcntl.LOCK_EX); print("locked", flush=True); time.sleep(60)'],
    start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
assert p.stdout.readline() == b'locked\\n'
"""


class ManagedAuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parent = self.root / "private"
        self.parent.mkdir(mode=0o700)
        self.parent.chmod(0o700)
        self.authority = self.parent / "authority"

    @requires_bwrap
    def test_real_service_starts_and_reports_authenticated_health(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority) as supervisor:
            self.assertEqual(supervisor.database, self.authority / "authority.sqlite3")
            self.assertEqual(supervisor.start(), {"health_status": 200, "engine": "Palimpsest"})
            supervisor.quiesce()
            state = operator_mode.read(operator_mode.default_path(supervisor.database))
            self.assertEqual(state["desired_mode"], operator_mode.DEGRADED_READ_ONLY)
            self.assertFalse(supervisor.child_alive)

    @requires_bwrap
    def test_verified_backup_requires_quiesced_exclusive_fence(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority) as supervisor:
            supervisor.start()
            with self.assertRaisesRegex(managed.SupervisorError, "requires proven"):
                with supervisor.backup_source():
                    self.fail("backup source exposed before quiescence")
            supervisor.quiesce()
            mode = operator_mode.default_path(supervisor.database)
            before = supervisor.database.read_bytes()
            with supervisor.backup_source() as source:
                with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                    operator_mode.configure(
                        mode, desired_mode=operator_mode.NORMAL, expected_revision=1,
                        principal=actor, reason="Competing transition", deadline=time.monotonic() + 0.05,
                    )
                with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
                    identity = conn.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()[0]
                report = recovery_drill.backup(
                    source, self.root / "backup.sqlite3", self.root / "evidence.json", expected_database_id=identity,
                )
                self.assertEqual(report["status"], "verified")
                self.assertEqual(report["database_id"], identity)
                self.assertEqual(source.read_bytes(), before)
            operator_mode.configure(
                mode, desired_mode=operator_mode.NORMAL, expected_revision=1,
                principal=actor, reason="Competing transition after release",
            )
            with self.assertRaisesRegex(managed.SupervisorError, "retain the read-only backup fence"):
                with supervisor.backup_source():
                    self.fail("changed revision accepted")

    @requires_bwrap
    def test_reaping_kills_even_a_descendant_in_another_session(self) -> None:
        entry = _DESCENDANT + managed._SERVICE_ENTRY
        with patch.object(managed, "_SERVICE_ENTRY", entry), managed.ManagedAuthority.enroll(self.authority) as owner:
            owner.start()
            with (self.authority / "descendant.lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owner.quiesce()
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @requires_bwrap
    def test_real_stalled_shutdown_never_admits_backup(self) -> None:
        entry = _DESCENDANT + """
import sys, time
sys.path.insert(0, '/runtime')
from palimpsest import backend_supervisor as m
publish = m._publish
def stall(message):
    if message == m._STOPPED:
        time.sleep(60)
    publish(message)
m._publish = stall
m._serve_owned()
"""
        with patch.object(managed, "_SERVICE_ENTRY", entry), managed.ManagedAuthority.enroll(self.authority) as owner:
            owner.start()
            with (self.authority / "descendant.lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(managed.SupervisorError, "did not confirm"):
                    owner.quiesce(timeout=0.5)
                self.assertFalse(owner.child_alive)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(operator_mode.read(operator_mode.default_path(owner.database))["revision"], 1)
            with self.assertRaisesRegex(managed.SupervisorError, "requires proven"):
                with owner.backup_source():
                    self.fail("backup admitted after shutdown timeout")
        self.assertFalse(owner.child_alive)

    def test_parent_replacement_refuses_start_even_with_same_authority_inode(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority) as owner:
            moved = self.parent.rename(self.root / "moved-parent")
            self.parent.mkdir(mode=0o700)
            (moved / self.authority.name).rename(self.authority)
            with patch.object(managed.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(managed.SupervisorError, "parent identity changed"):
                    owner.start()
                spawn.assert_not_called()

    @requires_bwrap
    def test_child_cannot_open_database_before_pidfd_transfer_is_accepted(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority) as owner:
            with patch.object(owner, "_authorize_child", side_effect=managed.SupervisorError("identity refused")):
                with self.assertRaisesRegex(managed.SupervisorError, "identity refused"):
                    owner.start()
            self.assertFalse(owner.child_alive)
            self.assertEqual(list(self.authority.iterdir()), [])

    def test_unowned_database_present_after_enrollment_is_never_started(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority) as owner:
            owner.database.write_bytes(b"foreign data")
            with patch.object(managed.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(managed.SupervisorError, "no longer empty"):
                    owner.start()
                spawn.assert_not_called()
            self.assertEqual(owner.database.read_bytes(), b"foreign data")

    def test_enrollment_refuses_existing_authority_path(self) -> None:
        self.authority.mkdir()
        with self.assertRaisesRegex(managed.SupervisorError, "exclusively enroll"):
            with managed.ManagedAuthority.enroll(self.authority):
                self.fail("existing authority path accepted")

    def test_enrollment_refuses_symlink_parent(self) -> None:
        real_parent = self.root / "real"
        real_parent.mkdir(mode=0o700)
        link = self.root / "linked"
        link.symlink_to(real_parent, target_is_directory=True)
        with self.assertRaisesRegex(managed.SupervisorError, "untrusted directory"):
            with managed.ManagedAuthority.enroll(link / "authority"):
                self.fail("symlinked parent accepted")

    def test_competing_enrollment_is_rejected(self) -> None:
        with managed.ManagedAuthority.enroll(self.authority):
            code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from palimpsest.backend_supervisor import ManagedAuthority, SupervisorError
try:
    with ManagedAuthority.enroll(Path(sys.argv[2])):
        raise SystemExit('competing authority owner accepted')
except SupervisorError as exc:
    print(exc)
"""
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", code, str(Path(__file__).resolve().parents[1]), str(self.authority)],
                capture_output=True, text=True, env={}, timeout=5, check=True,
            )
            self.assertEqual(result.stdout.strip(), "cannot exclusively enroll a new authority directory")


if __name__ == "__main__":
    unittest.main()
