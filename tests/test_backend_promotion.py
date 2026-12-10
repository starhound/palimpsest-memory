"""Owned persistent generation verification against released SQLite servers."""
import json
import multiprocessing
import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import backend_promotion as promotion
from palimpsest import backend_supervisor as supervisor
from palimpsest.backend_generation_journal import GenerationJournal
from palimpsest.backend_owner_ledger import OwnershipError
from palimpsest.backend_update_journal import JournalError
from tests.test_backend_managed_service import _DIGEST, _SEED


@unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires canonical wheels and Bubblewrap")
class BackendPromotionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source"
        self.runtime = self.root / "persistent"
        with patch.object(supervisor, "_SERVICE_ENTRY", _SEED + supervisor._SERVICE_ENTRY), \
             supervisor.ManagedAuthority.enroll(self.source) as owner:
            owner.start()
            owner.quiesce()
            identity, self.credential, self.sentinel = json.loads((self.source / "fixture-info.json").read_text())
            self.source_before = promotion._inventory(self.source)
            self.receipt = promotion.prepare_generation_pair(owner, self.runtime, versions=("0.16.1", "0.17.0"),
                                                             database_id=identity, deployment_digest="f" * 64,
                                                             record_id=self.sentinel, content_sha256=_DIGEST,
                                                             not_before=10)
        self.backup_before = promotion._inventory(self.runtime / "backup")

    def open(self, **kwargs):
        options = dict(deployment_digest="f" * 64, credential=self.credential,
                       record_id=self.sentinel, content_sha256=_DIGEST)
        return promotion.open_generation_service(self.runtime, binding=self.receipt["binding"], **(options | kwargs))

    def journal_state(self):
        with GenerationJournal.open(self.runtime / "control", binding=self.receipt["binding"]) as journal:
            return journal.state()

    def write_marker(self, dispatch):
        status, body = dispatch("remember", {"content": "persistent promoted service writes", "source": "fixture"})
        self.assertEqual(status, 200)
        return body["result"]["id"]

    def assert_source_and_backup_unchanged(self):
        self.assertEqual(promotion._inventory(self.source), self.source_before)
        self.assertEqual(promotion._inventory(self.runtime / "backup"), self.backup_before)

    def test_promoted_listener_persists_real_writes_on_clean_cold_reopen(self):
        self.assertEqual(self.journal_state()["active"], self.receipt["previous"])
        with patch.object(promotion.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(supervisor.SupervisorError, "not due"):
                with self.open(now=9):
                    self.fail("private transport admitted before the schedule")
            spawn.assert_not_called()
        with self.open(now=10) as dispatch:
            # A separate SQLite reader can observe the durable pointer while
            # the process-owning journal lock still refuses a second owner.
            import sqlite3
            from contextlib import closing
            path = self.runtime / "control" / "generation.sqlite3"
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT phase,active FROM generation").fetchone(),
                                 ("admitted", self.receipt["candidate"]))
            new_id = self.write_marker(dispatch)
        self.assertEqual(self.journal_state()["active"], self.receipt["candidate"])
        with GenerationJournal.open(self.runtime / "control", binding=self.receipt["binding"]) as journal:
            with self.assertRaisesRegex(JournalError, "rollback is forbidden"):
                journal.rollback()
        ctx = multiprocessing.get_context("fork")
        incoming, outgoing = ctx.Pipe(duplex=False)

        def fresh_owner():
            with self.open() as restarted:
                response = restarted("inspect", {"id": new_id})
            outgoing.send(response)

        child = ctx.Process(target=fresh_owner)
        with incoming, outgoing:
            child.start()
            child.join(30)
            if child.is_alive():
                child.kill()
                child.join(5)
                self.fail("independent persistent owner did not stop")
            self.assertEqual(child.exitcode, 0)
            self.assertTrue(incoming.poll(1))
            status, body = incoming.recv()
        self.assertEqual(status, 200)
        self.assertEqual((body["result"]["id"], body["result"]["content"]),
                         (new_id, "persistent promoted service writes"))
        self.assert_source_and_backup_unchanged()

    def test_failed_selected_protocol_restores_previous_before_clients(self):
        with self.refuse_candidate():
            with self.open() as previous:
                new_id = self.write_marker(previous)
        self.assertEqual(self.journal_state()["active"], self.receipt["previous"])
        with self.open() as restart:
            status, body = restart("inspect", {"id": new_id})
            self.assertEqual(status, 200)
            self.assertEqual(body["result"]["id"], new_id)
        self.assert_source_and_backup_unchanged()

    def refuse_candidate(self):
        real_listener = promotion._listener

        def inject_candidate_auth_refusal(tree, data, before, packet, **kwargs):
            if data.parent.name == self.receipt["candidate"]:
                packet = promotion._verified_payload("wrong-fixture-token", self.sentinel, _DIGEST,
                                                     writable_trial=True, persistent=True)
            return real_listener(tree, data, before, packet, **kwargs)

        return patch.object(promotion, "_listener", side_effect=inject_candidate_auth_refusal)

    def test_uncertain_selected_start_never_retries_or_falls_back(self):
        with patch.object(promotion, "_receive_pidfd", side_effect=supervisor.SupervisorError("missing readiness receipt")):
            with self.assertRaisesRegex(supervisor.SupervisorError, "missing readiness receipt"):
                with self.open():
                    self.fail("unverified candidate admitted")
        self.assertEqual(self.journal_state()["phase"], "selected")
        self.assertEqual(self.journal_state()["active"], self.receipt["candidate"])
        with patch.object(promotion.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OwnershipError, "unresolved"):
                with self.open():
                    self.fail("candidate retried or previous generation started without exit proof")
            spawn.assert_not_called()
        self.assert_source_and_backup_unchanged()

    def test_changed_deployment_binding_refuses_before_spawn(self):
        for options, message in (({"deployment_digest": "0" * 64}, "deployment configuration"),
                                 ({"record_id": "different-record"}, "retained-record binding")):
            with self.subTest(options=options), patch.object(promotion.subprocess, "Popen") as spawn:
                with self.assertRaisesRegex(supervisor.SupervisorError, message):
                    with self.open(**options):
                        self.fail("changed deployment admitted")
                spawn.assert_not_called()
        self.assertEqual(self.journal_state()["phase"], "prepared")
        self.assert_source_and_backup_unchanged()

    def test_committed_owner_death_preserves_acknowledged_write(self):
        import socket

        parent, wire = socket.socketpair(type=socket.SOCK_SEQPACKET)
        real_receive = promotion._receive_pidfd

        def observe_namespace(control, deadline):
            fd = real_receive(control, deadline)
            socket.send_fds(wire, [b"I"], [fd])
            return fd

        def process():
            parent.close()
            with patch.object(promotion, "_receive_pidfd", side_effect=observe_namespace), self.open() as dispatch:
                wire.sendall(self.write_marker(dispatch).encode())
                if wire.recv(1) != b"K":
                    raise AssertionError("missing crash authorization")
                os.kill(os.getpid(), signal.SIGKILL)

        child = multiprocessing.get_context("fork").Process(target=process)
        with parent, wire:
            child.start()
            wire.close()
            try:
                parent.settimeout(20)
                msg, fds, _, _ = socket.recv_fds(parent, 1, 1)
                self.assertEqual((msg, len(fds)), (b"I", 1))
                fd = fds[0]
                try:
                    new_id = parent.recv(1024).decode()
                    self.assertTrue(new_id)
                    with patch.object(promotion.subprocess, "Popen") as spawn:
                        with self.assertRaisesRegex(JournalError, "already owned"):
                            with self.open():
                                self.fail("a live supervisor still owns the journal")
                        spawn.assert_not_called()
                    parent.sendall(b"K")
                    child.join(20)
                    self.assertEqual(child.exitcode, -signal.SIGKILL)
                    self.assertTrue(supervisor._wait_pidfd(fd, 10), "old namespace still running")
                finally:
                    os.close(fd)
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(5)
        self.assertEqual(self.journal_state()["phase"], "admitted")
        self.assertEqual(self.journal_state()["active"], self.receipt["candidate"])
        with GenerationJournal.open(self.runtime / "control", binding=self.receipt["binding"]) as journal:
            evidence = journal.launch()
        open_pidfd = os.pidfd_open
        # Model a host PID recycled by an unrelated, live process. Its pidfd
        # is real; a live occupant must cause conservative refusal, not a signal.
        with patch.object(promotion.os, "pidfd_open", side_effect=lambda _: open_pidfd(os.getpid())) as occupied, \
             patch.object(promotion.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OwnershipError, "still running"):
                with self.open():
                    self.fail("original PID is not proven clear")
            occupied.assert_called_once_with(evidence[2])
            spawn.assert_not_called()
        with patch.object(promotion, "_host_boot", return_value="0" * 64), \
             patch.object(promotion.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OwnershipError, "unresolved"):
                with self.open():
                    self.fail("mismatched boot admitted")
            spawn.assert_not_called()
        with GenerationJournal.open(self.runtime / "control", binding=self.receipt["binding"]) as journal:
            self.assertEqual(journal.launch(), evidence)
        with self.open() as restarted:
            status, body = restarted("inspect", {"id": new_id})
            self.assertEqual(status, 200)
            self.assertEqual((body["result"]["id"], body["result"]["content"]),
                             (new_id, "persistent promoted service writes"))
        self.assertEqual(self.journal_state()["active"], self.receipt["candidate"])
        self.assert_source_and_backup_unchanged()

    def test_ambiguous_committed_launch_refuses_before_spawn(self):
        with self.open():
            pass
        with patch.object(promotion, "_receive_pidfd", side_effect=supervisor.SupervisorError("missing readiness receipt")):
            with self.assertRaisesRegex(supervisor.SupervisorError, "missing readiness receipt"):
                with self.open():
                    self.fail("unexpected admission")
        self.assertEqual(self.journal_state()["phase"], "idle")
        with patch.object(promotion.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(OwnershipError, "unresolved"):
                with self.open():
                    self.fail("new owner started on incomplete evidence")
            spawn.assert_not_called()
        self.assert_source_and_backup_unchanged()


if __name__ == "__main__":
    unittest.main()