"""Durable runtime selection regression tests on an owned scratch filesystem."""
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

from palimpsest.backend_update_journal import CutoverJournal, JournalError
from palimpsest.backend_update_rehearsal import ProbeRejected, rehearse_cold_start

A = "a" * 64
B = "b" * 64
_ROOT = Path(__file__).resolve().parents[1]


class CutoverJournalTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "control"

    def test_pending_selection_survives_failed_start_and_resume(self):
        with CutoverJournal.create(self.path, A) as journal:
            self.assertFalse(journal.schedule(A, not_before=2))
            self.assertTrue(journal.schedule(B, not_before=10))
        with CutoverJournal.open(self.path) as journal:
            self.assertFalse(journal.switch(now=9))
            self.assertEqual(journal.state()["active"], A)
            self.assertTrue(journal.switch(now=10))
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["active"], B)
            journal.begin_rollback()
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["phase"], "rolling_back")
            journal.begin_rollback()
            journal.finish_rollback()
            self.assertEqual(journal.state(), dict(active=A, previous=None, candidate=None, phase="idle", not_before=None))

    def test_switch_survives_sigkill_at_commit_boundary(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)
        code = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from palimpsest.backend_update_journal import CutoverJournal
with CutoverJournal.open(sys.argv[2]) as journal:
    assert journal.switch(now=10)
    os.kill(os.getpid(), signal.SIGKILL)
"""
        crash = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(_ROOT), str(self.path)],
                               env={}, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=False)
        self.assertEqual(crash.returncode, -signal.SIGKILL, crash.stderr)
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state(), dict(active=B, previous=A, candidate=B, phase="switched", not_before=10))

    def test_distinct_connection_cannot_open_while_owner_holds_journal(self):
        with CutoverJournal.create(self.path, A) as journal:
            with self.assertRaisesRegex(JournalError, "is locked"):
                with CutoverJournal.open(self.path):
                    self.fail("second owner admitted")
            self.assertEqual(journal.state()["active"], A)

    def test_missing_lock_refuses_without_recreating_it(self):
        with CutoverJournal.create(self.path, A):
            pass
        lock = self.path / "lock"
        lock.unlink()
        before = (self.path / "journal.sqlite3").read_bytes()
        with self.assertRaisesRegex(JournalError, "cannot open"):
            with CutoverJournal.open(self.path):
                self.fail("missing lock accepted")
        self.assertFalse(lock.exists())
        self.assertEqual((self.path / "journal.sqlite3").read_bytes(), before)

    def test_invalid_phase_and_same_digest_transitions_refuse(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=1)
            with self.assertRaisesRegex(JournalError, "requires switched"):
                journal.commit()
            with self.assertRaisesRegex(JournalError, "requires idle"):
                journal.schedule(A, not_before=2)
            self.assertTrue(journal.switch(now=1))
            journal.commit()
            self.assertEqual(journal.state()["active"], B)
            self.assertEqual(journal.state()["phase"], "idle")

    def test_reopen_of_unrecognized_schema_refuses(self):
        with CutoverJournal.create(self.path, A):
            pass
        with closing(sqlite3.connect(self.path / "journal.sqlite3")) as db:
            db.execute("CREATE TABLE unexpected(payload TEXT)")
        with self.assertRaisesRegex(JournalError, "unrecognized"):
            with CutoverJournal.open(self.path):
                self.fail("unrecognized journal admitted")

    def test_ambiguous_readback_poisoned_until_fresh_recovery(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)
            original = journal.state
            reads = 0

            def fail_readback():
                nonlocal reads
                reads += 1
                if reads == 2:
                    raise JournalError("injected readback failure after commit")
                return original()

            with patch.object(journal, "state", side_effect=fail_readback):
                with self.assertRaisesRegex(JournalError, "injected readback failure"):
                    journal.switch(now=10)
            with self.assertRaisesRegex(JournalError, "outcome uncertain"):
                journal.state()
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["phase"], "switched")
            self.assertEqual(journal.state()["active"], B)

    def test_refused_fence_never_starts_or_switches_a_runtime(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)

        @contextmanager
        def refused():
            raise JournalError("fence unavailable")
            yield

        with self.assertRaisesRegex(JournalError, "fence unavailable"):
            rehearse_cold_start(self.path, now=10, quiesced_source=refused(),
                                probe=lambda *_: self.fail("runtime launched without fence"))
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["phase"], "scheduled")

    def test_unproven_teardown_does_not_try_rollback_in_same_attempt(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)
        seen = []

        def uncertain(digest, checkpoint, _source):
            seen.append((digest, checkpoint))
            return checkpoint != "post_switch"

        with self.assertRaisesRegex(JournalError, "did not report a verified and reaped runtime"):
            rehearse_cold_start(self.path, now=10, quiesced_source=nullcontext(), probe=uncertain)
        self.assertEqual(seen, [(B, "pre_switch"), (B, "post_switch")])
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["phase"], "switched")

    def test_failed_rollback_probe_keeps_recovery_pending(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)
            journal.switch(now=10)

        def refuse_previous(digest, checkpoint, _source):
            self.assertEqual((digest, checkpoint), (A, "rollback"))
            raise ProbeRejected("previous runtime did not verify")

        with self.assertRaisesRegex(ProbeRejected, "previous runtime did not verify"):
            rehearse_cold_start(self.path, now=11, quiesced_source=nullcontext(), probe=refuse_previous)
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual(journal.state()["phase"], "rolling_back")
            self.assertEqual(journal.state()["active"], A)

    def test_missing_verified_rollback_runtime_refuses_before_launch(self):
        with CutoverJournal.create(self.path, A) as journal:
            journal.schedule(B, not_before=10)
        with self.assertRaisesRegex(JournalError, "both be canonically verified"):
            rehearse_cold_start(self.path, now=10, quiesced_source=nullcontext(), verified_digests={B},
                                probe=lambda *_: self.fail("probe launched without a verified rollback runtime"))
        with CutoverJournal.open(self.path) as journal:
            self.assertEqual((journal.state()["active"], journal.state()["phase"]), (A, "scheduled"))


if __name__ == "__main__":
    unittest.main()
