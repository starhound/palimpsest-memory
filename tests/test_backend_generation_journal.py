"""Persistent generation journal: pre-admission rollback and post-admission refusal."""
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from palimpsest.backend_generation_journal import GenerationJournal
from palimpsest.backend_update_journal import JournalError

_BINDING = "a" * 64
_OLD = "b" * 64
_NEW = "c" * 64


class GenerationJournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "control"

    def test_lifecycle_forbids_rollback_after_commit_and_clean_finish(self):
        with GenerationJournal.create(self.path, binding=_BINDING, active=_OLD) as journal:
            journal.prepare(_NEW)
            journal.select()
            journal.admit()
            with self.assertRaisesRegex(JournalError, "rollback is forbidden"):
                journal.rollback()
            journal.finish()
        with GenerationJournal.open(self.path, binding=_BINDING) as journal:
            self.assertEqual(journal.state(), dict(active=_NEW, previous=None, candidate=None, phase="idle"))
            with self.assertRaisesRegex(JournalError, "rollback is forbidden"):
                journal.rollback()

    def test_exact_process_kill_on_either_side_of_admission(self):
        for admitted in (False, True):
            with self.subTest(admitted=admitted):
                path = self.path.with_name(f"journal-{admitted}")
                with GenerationJournal.create(path, binding=_BINDING, active=_OLD) as journal:
                    journal.prepare(_NEW)
                source = """
import os, signal, sys
sys.path.insert(0, sys.argv[1])
from palimpsest.backend_generation_journal import GenerationJournal
with GenerationJournal.open(sys.argv[2], binding=sys.argv[3]) as journal:
    journal.select()
    if sys.argv[4] == 'True':
        journal.admit()
    os.kill(os.getpid(), signal.SIGKILL)
"""
                killed = subprocess.run([sys.executable, "-I", "-B", "-c", source,
                                         str(Path(__file__).resolve().parents[1]), str(path), _BINDING, str(admitted)],
                                        stdin=subprocess.DEVNULL, capture_output=True, env={}, timeout=5, check=False)
                self.assertEqual(killed.returncode, -signal.SIGKILL, killed.stderr)
                with GenerationJournal.open(path, binding=_BINDING) as journal:
                    self.assertEqual(journal.state()["active"], _NEW)
                    if admitted:
                        self.assertEqual(journal.state()["phase"], "admitted")
                        with self.assertRaisesRegex(JournalError, "rollback is forbidden"):
                            journal.rollback()
                    else:
                        self.assertEqual(journal.state()["phase"], "selected")
                        journal.rollback()
                        self.assertEqual(journal.state()["active"], _OLD)

    def test_lock_and_authority_binding_are_mandatory(self):
        with GenerationJournal.create(self.path, binding=_BINDING, active=_OLD):
            with self.assertRaisesRegex(JournalError, "already owned"):
                with GenerationJournal.open(self.path, binding=_BINDING):
                    self.fail("competing owner admitted")
        with self.assertRaisesRegex(JournalError, "binding mismatch"):
            with GenerationJournal.open(self.path, binding="d" * 64):
                self.fail("different enrollment admitted")
        lock = self.path / "generation.lock"
        lock.unlink()
        with self.assertRaisesRegex(JournalError, "cannot exclusively open"):
            with GenerationJournal.open(self.path, binding=_BINDING):
                self.fail("missing lock admitted")
        self.assertFalse(lock.exists())


if __name__ == "__main__":
    unittest.main()
