"""Writable trial reservation and reaping-receipt controls."""
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.backend_owner_ledger import OwnershipError, reserve_writable_trial

_BINDING = "a" * 64


class WritableTrialLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "owner"

    def test_clean_receipt_allows_reclaim_of_exact_binding_only(self):
        with reserve_writable_trial(self.path, binding=_BINDING) as reaped:
            with self.assertRaisesRegex(OwnershipError, "competing"):
                with reserve_writable_trial(self.path, binding=_BINDING):
                    self.fail("competing writable owner admitted")
            reaped()
        with self.assertRaisesRegex(OwnershipError, "differently bound"):
            with reserve_writable_trial(self.path, binding="b" * 64):
                self.fail("different authority or config admitted")
        with reserve_writable_trial(self.path, binding=_BINDING) as reaped:
            reaped()

    def test_sigkill_leaves_durable_pending_and_refuses_new_owner(self):
        code = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from palimpsest.backend_owner_ledger import reserve_writable_trial
with reserve_writable_trial(sys.argv[2], binding=sys.argv[3]):
    os.kill(os.getpid(), signal.SIGKILL)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(Path(__file__).resolve().parents[1]),
                                 str(self.path), _BINDING], env={}, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5, check=False)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        with self.assertRaisesRegex(OwnershipError, "unresolved"):
            with reserve_writable_trial(self.path, binding=_BINDING):
                self.fail("orphaned reservation was cleared")

    def test_missing_control_lock_is_not_recreated(self):
        with reserve_writable_trial(self.path, binding=_BINDING) as reaped:
            reaped()
        lock = self.path / "lock"
        lock.unlink()
        before = (self.path / "ownership.sqlite3").read_bytes()
        with self.assertRaises(OwnershipError):
            with reserve_writable_trial(self.path, binding=_BINDING):
                self.fail("writable owner admitted without the existing lock")
        self.assertFalse(lock.exists())
        self.assertEqual((self.path / "ownership.sqlite3").read_bytes(), before)

    def test_ambiguous_pending_transaction_refuses_without_opening_sqlite(self):
        with reserve_writable_trial(self.path, binding=_BINDING) as reaped:
            reaped()
        journal = self.path / "ownership.sqlite3-journal"
        journal.write_bytes(b"unknown transaction")
        with self.assertRaisesRegex(OwnershipError, "unresolved writable-trial ledger transaction"):
            with reserve_writable_trial(self.path, binding=_BINDING):
                self.fail("writable owner admitted despite an uncertain transaction")
        self.assertEqual(journal.read_bytes(), b"unknown transaction")


if __name__ == "__main__":
    unittest.main()
