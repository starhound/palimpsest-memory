import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from adapters import opensearch_document_checkpoint as checkpoint


class GitJournalHistoryTest(unittest.TestCase):
    binding = 'a' * 64
    active = checkpoint.GitSyncCheckpoint(binding, 'b' * 64, 'c' * 64, 'd' * 64, 'confirmed')
    receipt = checkpoint._CompletedGitSyncReceipt(binding, active.base, active.target, active.plan)

    def test_same_slot_legacy_and_versioned_reads(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with checkpoint.maintain_git_sync(directory, 'test', self.binding) as journal:
                self.assertEqual(journal.completed_history(), ())
                journal.save(replace(self.active, phase='pending'))
                self.assertEqual(journal.completed_history(), ())
                journal.save(self.active)
                slot = Path(directory) / journal.name
                legacy = slot.read_bytes()
                self.assertEqual(json.loads(legacy), asdict(self.active))
                self.assertEqual(journal.completed_history(), (self.receipt,))
                self.assertEqual(slot.read_bytes(), legacy)
                pending = replace(self.active, phase='pending')
                raw = checkpoint._encode_history(pending, (self.receipt,))
                slot.write_bytes(raw)
                self.assertEqual(journal.completed_history(), (self.receipt,))
                self.assertEqual(slot.read_bytes(), raw)
                with self.assertRaises(ValueError):
                    journal.read()  # Legacy runtime must not proceed to overwrite the envelope.

    def test_opt_in_transitions(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with checkpoint.maintain_git_sync(directory, 'test', self.binding) as journal:
                journal.save(self.active)
            pending = replace(self.active, base=self.active.target, phase='pending')
            with checkpoint.maintain_git_sync(directory, 'test', self.binding, history=True) as journal:
                journal.save(pending)
                self.assertEqual(journal.completed_history(), (self.receipt,))
                with self.assertRaises(ValueError):
                    journal.save(replace(pending, plan='0' * 64))
                with self.assertRaises(ValueError):
                    journal.save(self.active)
                journal.save(replace(pending, phase='confirmed'))
                self.assertEqual(journal.completed_history(), (self.receipt, checkpoint._receipt(pending)))
            with checkpoint.maintain_git_sync(directory, 'test', self.binding) as journal:
                with self.assertRaises(ValueError):
                    journal.save(self.active)

    def test_legacy_pending_recovery_and_eviction(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            pending = replace(self.active, phase='pending')
            with checkpoint.maintain_git_sync(directory, 'test', self.binding) as journal:
                journal.save(pending)
            with checkpoint.maintain_git_sync(directory, 'test', self.binding, history=True) as journal:
                self.assertEqual(journal.read(), pending)
                self.assertEqual(journal.completed_history(), ())
                journal.save(pending)
                journal.save(self.active)
                receipts = [self.receipt]
                for digit in '12345':
                    pending = replace(pending, base=pending.target, target=digit * 64)
                    journal.save(pending)
                    self.assertEqual(journal.completed_history(), tuple(receipts[-4:]))
                    journal.save(replace(pending, phase='confirmed'))
                    receipts.append(checkpoint._receipt(pending))
                self.assertEqual(journal.completed_history(), tuple(receipts[-4:]))

    def test_lock_and_confirmed_directory_fsync_failure(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with checkpoint.maintain_git_sync(directory, 'test', self.binding, history=True) as journal:
                journal.save(replace(self.active, phase='pending'))
                with self.assertRaisesRegex(RuntimeError, 'holds the Git sync lock'):
                    with checkpoint.maintain_git_sync(directory, 'test', self.binding):
                        self.fail('acquired a competing lock')
                real_fsync = checkpoint.os.fsync

                def fail_directory(fd):
                    if fd == journal.directory:
                        raise OSError('directory fsync')
                    real_fsync(fd)

                with patch.object(checkpoint.os, 'fsync', side_effect=fail_directory):
                    with self.assertRaisesRegex(OSError, 'directory fsync'):
                        journal.save(self.active)
                    with self.assertRaisesRegex(OSError, 'directory fsync'):
                        journal.completed_history()
                self.assertEqual(journal.completed_history(), (self.receipt,))

    def test_four_full_receipts_round_trip_without_reordering(self):
        receipts = (self.receipt, *(replace(self.receipt, plan=c * 64) for c in 'ef0'))
        active = replace(self.active, plan=receipts[-1].plan)
        raw = checkpoint._encode_history(active, receipts)
        self.assertLessEqual(len(raw), 2048)
        self.assertEqual(checkpoint._decode_history(raw, self.binding), (active, receipts))

    def test_history_decoder_accepts_exact_byte_limit_only(self):
        raw = checkpoint._encode_history(self.active, (self.receipt,))
        limit = 2048
        self.assertLess(len(raw), limit)
        at_limit = raw.ljust(limit)
        self.assertEqual(len(at_limit), limit)
        self.assertEqual(checkpoint._decode_history(at_limit, self.binding), (self.active, (self.receipt,)))
        with self.assertRaisesRegex(ValueError, 'invalid Git sync checkpoint'):
            checkpoint._decode_history(at_limit + b' ', self.binding)

    def test_retained_receipt_does_not_authorize_replay_of_an_older_plan(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with checkpoint.maintain_git_sync(directory, 'test', self.binding, history=True) as journal:
                first = replace(self.active, phase='pending')
                journal.save(first)
                journal.save(self.active)
                second = replace(first, base=first.target, target='e' * 64, plan='f' * 64)
                confirmed = replace(second, phase='confirmed')
                journal.save(second)
                journal.save(confirmed)
                expected = (self.receipt, checkpoint._receipt(confirmed))
                slot = Path(directory) / journal.name
                before = slot.read_bytes()
                with patch.object(checkpoint.os, 'replace', wraps=checkpoint.os.replace) as replace_slot:
                    with self.assertRaisesRegex(ValueError, 'advance from the confirmed target'):
                        journal.save(first)
                    replace_slot.assert_not_called()
                self.assertEqual(slot.read_bytes(), before)
                self.assertEqual(journal.completed_history(), expected)
                journal.save(second)
                self.assertEqual(journal.completed_history(), expected)
                journal.save(confirmed)
                self.assertEqual(slot.read_bytes(), before)
                self.assertEqual(journal.completed_history(), expected)

    def test_rejects_invalid_envelopes(self):
        receipt = asdict(self.receipt)
        active = asdict(self.active)
        valid = dict(version=1, active=active, completed=[receipt])
        variants = [dict(valid, version=True), dict(valid, version=2),
                    dict(valid, extra=None), dict(valid, completed=[]),
                    dict(valid, completed=[receipt, receipt]),
                    dict(valid, completed=[dict(receipt, plan=c * 64) for c in 'def01']),
                    dict(valid, completed=[dict(receipt, binding='0' * 64)]),
                    dict(valid, completed=[dict(receipt, target='0' * 64)]),
                    dict(valid, completed=[dict(receipt, base=False)]),
                    dict(valid, active=dict(active, binding='0' * 64)),
                    dict(valid, active=dict(active, phase='unknown'))]
        raw = json.dumps(valid).encode()
        for data in [*(json.dumps(v).encode() for v in variants),
                     b'{"version":1,' + raw[1:], raw.ljust(2049), raw[:-1]]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                checkpoint._decode_history(data, self.binding)
        with self.assertRaises(ValueError):
            checkpoint._encode_history(self.active, (self.receipt, self.receipt))
