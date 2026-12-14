"""Independent public-API lifecycle regressions using synthetic native records."""
import sqlite3
import tempfile
import unittest
from pathlib import Path

from palimpsest import cognition
from palimpsest.security import AuthenticationError, CredentialRegistry
from palimpsest.store import Store


class CognitionLifecycle(unittest.TestCase):
    def test_explicit_revoke_cannot_rotate_or_transfer_to_same_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "source.sqlite", "lifecycle-test", "workspace")
            ident = store.remember("Synthetic blue card.", "user")["id"]
            store.provenance_repair(ident, source_ref="synthetic-fixture")
            registry = CredentialRegistry(store)
            reader = registry.provision("reader", "test", "workspace")
            admin = registry.provision("admin", "test", "workspace", "admin")
            actor = registry.authenticate(admin["token"])
            source = cognition.Native(store, reader["token"])
            db = cognition.sidecar(root / "sidecar")
            try:
                db.execute("BEGIN IMMEDIATE")
                bound = cognition.run(db, source, "bind", {"ids": [ident]}, confirm=True)
                self.assertEqual(bound["refs"][0]["id"], ident)
                registry.revoke(reader["credential_id"], actor=actor)
                with self.assertRaises(AuthenticationError):
                    registry.authenticate(reader["token"])
                with self.assertRaisesRegex(ValueError, "credential not found"):
                    registry.rotate(reader["credential_id"], actor=actor)
                self.assertEqual(cognition.run(db, source, "refs", {}), {"status": "unavailable"})
                with self.assertRaises(sqlite3.IntegrityError):
                    registry.provision("reader", "test", "workspace")
                other = registry.provision("reader", "second-deployment", "workspace")
                self.assertNotEqual(reader["principal_id"], other["principal_id"])
                with self.assertRaises(PermissionError):
                    cognition.run(db, cognition.Native(store, other["token"]), "refs", {})
            finally:
                db.close()

    def test_owner_binding_revocation_regrant_and_revision_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "source.sqlite", "lifecycle-test", "workspace")
            memory = store.remember("Synthetic procedure: fold the blue card.", "user")
            ident = memory["id"]
            store.provenance_repair(ident, source_ref="synthetic-fixture")
            registry = CredentialRegistry(store)
            reader = registry.provision("reader", "test", "workspace")
            admin = registry.provision("admin", "test", "workspace", "admin")
            source = cognition.Native(store, reader["token"])
            owner_db = cognition.sidecar(root / "owner-sidecar")
            other_db = cognition.sidecar(root / "other-sidecar")
            try:
                owner_db.execute("BEGIN IMMEDIATE")
                bound = cognition.run(owner_db, source, "bind", {"ids": [ident]}, confirm=True)
                self.assertEqual(bound["refs"][0]["id"], ident)
                other_reader = registry.provision("other-reader", "test", "workspace")
                other_source = cognition.Native(store, other_reader["token"])
                other_db.execute("BEGIN IMMEDIATE")
                cognition.run(other_db, other_source, "bind", {"ids": [ident]}, confirm=True)
                with self.assertRaises(PermissionError):
                    cognition.run(other_db, source, "refs", {})

                replacement = registry.rotate(reader["credential_id"], actor=registry.authenticate(admin["token"]))
                with self.assertRaises(AuthenticationError):
                    registry.authenticate(reader["token"])
                renewed = registry.authenticate(replacement["token"])
                self.assertEqual(renewed.principal_id, reader["principal_id"])
                self.assertNotEqual(renewed.credential_id, reader["credential_id"])
                self.assertEqual(cognition.run(owner_db, source, "refs", {}), {"status": "unavailable"})
                new_source = cognition.Native(store, replacement["token"])
                # A credential rotation is a distinct owner binding; it cannot adopt
                # the old sidecar, even when the same named actor is reprovisioned.
                with self.assertRaises(PermissionError):
                    cognition.run(owner_db, new_source, "refs", {})

                fresh_db = cognition.sidecar(root / "fresh-sidecar")
                try:
                    fresh_db.execute("BEGIN IMMEDIATE")
                    fresh_ref = cognition.run(fresh_db, new_source, "bind", {"ids": [ident]}, confirm=True)["refs"][0]
                    plan = {"procedure_id": "fold-card", "version": "v1"}
                    procedure = {"refs": [fresh_ref], "preconditions": {},
                                 "steps": [{"id": "fold", "text": "Fold the card"}], "alternatives": []}
                    self.assertEqual(cognition.run(fresh_db, new_source, "practice.put_procedure",
                                                   dict(plan, procedure=procedure), confirm=True)["status"], "created")
                    self.assertEqual(cognition.run(fresh_db, new_source, "practice.get_procedure", plan)["procedure"], procedure)
                    # Source replacement changes its revision; pinned procedure evidence
                    # must be withheld rather than served from the sidecar.
                    store.forget(ident)
                    replacement_memory = store.remember("Synthetic procedure: fold the green card.", "user")
                    store.provenance_repair(replacement_memory["id"], source_ref="synthetic-fixture")
                    self.assertEqual(cognition.run(fresh_db, new_source, "practice.get_procedure", plan), {"status": "unavailable"})
                finally:
                    fresh_db.close()
            finally:
                owner_db.close()
                other_db.close()


if __name__ == "__main__":
    unittest.main()
