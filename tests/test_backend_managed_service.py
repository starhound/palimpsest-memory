"""Owned-process integration of the canonical read-only release verification path."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import backend_managed_service as integration
from palimpsest import backend_supervisor as supervisor
from palimpsest import updater
from palimpsest.backend_owner_ledger import OwnershipError
from palimpsest.backend_update_journal import CutoverJournal

OLD = "13effc8f0ad61f550ff7602ff367a82742652e01a4257ac90e22c42bd61b33bf"
NEW = "713b278a0232763550f5266e8b3be4dc1a8f2e19e149bd9ff95f092a602510c9"
_MARKER = "Cedar budget uses copper tokens"
_DIGEST = hashlib.sha256(_MARKER.encode()).hexdigest()
_SEED = r'''
import json, sqlite3, sys
from contextlib import closing
from pathlib import Path
sys.path.insert(0, '/runtime')
from adapters import global_http
serve = global_http.serve
def seeded(path, host, port, token, **kwargs):
    server = serve(path, host, port, token, **kwargs)
    service = server.RequestHandlerClass.service
    principal = service.security.authenticate(token)
    row = service.dispatch('remember', {'content': 'Cedar budget uses copper tokens', 'source': 'fixture'}, principal=principal)
    with closing(sqlite3.connect(Path(path).as_uri() + '?mode=ro', uri=True)) as db:
        identity, = db.execute("SELECT value FROM schema_meta WHERE key='database_id'").fetchone()
    (Path(path).parent / 'fixture-info.json').write_text(json.dumps([identity, token, row['id']]))
    return server

global_http.serve = seeded
'''


class ManagedServiceIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "authority"
        self.control = self.root / "control"

    def test_failed_verification_does_not_start_or_mount_a_candidate(self):
        with supervisor.ManagedAuthority.enroll(self.source) as owner, \
             patch.object(integration, "verified_backend_runtimes", side_effect=updater.UpdateError("verification failed")), \
             patch.object(integration.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(updater.UpdateError, "verification failed"):
                integration.rehearse_managed_cold_start(
                    owner, self.control, now=10, versions=("0.17.0",), database_id="fixture",
                    credential="valid-fixture-format", record_id="id", content_sha256=_DIGEST,
                )
            spawn.assert_not_called()
            self.assertFalse(owner.database.exists())
            self.assertFalse(self.control.exists())

    @unittest.skipUnless(os.environ.get("PALIMPSEST_RUN_CANONICAL_PROBE") == "1", "requires canonical wheels and Bubblewrap")
    def test_owned_quiescence_to_scheduled_two_release_protocol_check(self):
        with patch.object(supervisor, "_SERVICE_ENTRY", _SEED + supervisor._SERVICE_ENTRY), \
             supervisor.ManagedAuthority.enroll(self.source) as owner:
            owner.start()
            owner.quiesce()
            self.assertFalse(owner.child_alive)
            identity, credential, record_id = json.loads((self.source / "fixture-info.json").read_text())
            before = integration._inventory(self.source)
            with CutoverJournal.create(self.control, OLD) as journal:
                self.assertTrue(journal.schedule(NEW, not_before=10))
            kwargs = dict(versions=("0.16.1", "0.17.0"), database_id=identity, credential=credential,
                          record_id=record_id, content_sha256=_DIGEST)
            # Verify both the before-due prior startup and the due candidate on
            # actual read-only mounts through the fixed product probe.
            self.assertEqual(integration.rehearse_managed_cold_start(owner, self.control, now=9, **kwargs),
                             {"status": "started", "active": OLD})
            self.assertEqual(integration.rehearse_managed_cold_start(owner, self.control, now=10, **kwargs),
                             {"status": "updated", "active": NEW})
            self.assertEqual(integration._inventory(self.source), before)
            with CutoverJournal.open(self.control) as journal:
                self.assertEqual((journal.state()["active"], journal.state()["phase"]), (NEW, "idle"))

            rollback = self.root / "rollback"
            with CutoverJournal.create(rollback, OLD) as journal:
                journal.schedule(NEW, not_before=10)
            launch = integration._launch_read_only
            outcomes = []

            def reject_only_post_switch(tree, snapshot, packet):
                if len(outcomes) == 1:
                    denied = integration._verified_payload("wrong-fixture-credential", record_id, _DIGEST)
                    status = launch(tree, snapshot, denied)
                else:
                    status = launch(tree, snapshot, packet)
                outcomes.append((tree.name, status))
                return status

            with patch.object(integration, "_launch_read_only", side_effect=reject_only_post_switch):
                self.assertEqual(integration.rehearse_managed_cold_start(owner, rollback, now=10, **kwargs),
                                 {"status": "rolled_back", "active": OLD})
            self.assertEqual(outcomes, [(f"runtime-{NEW}", 0), (f"runtime-{NEW}", 20), (f"runtime-{OLD}", 0)])
            with CutoverJournal.open(rollback) as journal:
                self.assertEqual((journal.state()["active"], journal.state()["phase"]), (OLD, "idle"))
            self.assertEqual(integration._inventory(self.source), before)

            writable = self.root / "writable"
            with CutoverJournal.create(writable, OLD) as journal:
                journal.schedule(NEW, not_before=10)
            self.assertEqual(integration.rehearse_managed_cold_start(owner, writable, now=9, writable_trial=True, **kwargs),
                             {"status": "started", "active": OLD})
            self.assertEqual(integration.rehearse_managed_cold_start(owner, writable, now=10, writable_trial=True, **kwargs),
                             {"status": "updated", "active": NEW})
            self.assertEqual(integration._inventory(self.source), before)

            changed = self.root / "startup-changed"
            with CutoverJournal.create(changed, OLD) as journal:
                journal.schedule(NEW, not_before=10)
            mutated = integration._DRIVER.replace(
                "control.sendall(b'R')",
                "import sqlite3\n"
                "            with sqlite3.connect('/restore/authority.sqlite3') as con:\n"
                "                con.execute('CREATE TABLE unexpected_startup_change(x)')\n"
                "            control.sendall(b'R')",
            )
            self.assertNotEqual(mutated, integration._DRIVER)
            with patch.object(integration, "_DRIVER", mutated):
                with self.assertRaisesRegex(supervisor.SupervisorError, "changed the copy before protocol"):
                    integration.rehearse_managed_cold_start(owner, changed, now=10, writable_trial=True, **kwargs)
            with CutoverJournal.open(changed) as journal:
                self.assertEqual((journal.state()["active"], journal.state()["phase"]), (OLD, "scheduled"))
            with patch.object(integration, "_launch") as start:
                with self.assertRaisesRegex(OwnershipError, "unresolved"):
                    integration.rehearse_managed_cold_start(owner, changed, now=10, writable_trial=True, **kwargs)
                start.assert_not_called()
            self.assertEqual(integration._inventory(self.source), before)


if __name__ == "__main__":
    unittest.main()
