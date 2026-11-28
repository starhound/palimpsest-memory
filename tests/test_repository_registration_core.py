"""Direct and Service registration custody, admission, replay and rollback."""

import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from palimpsest.service import Service
from palimpsest.store import Store


class RegistrationCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "app.py").write_text("def fixture(): return 1\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        self.revision = self.git("rev-parse", "HEAD")
        self.path = self.root / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store, require_principal=True)
        self.service.security.provision(
            "operator", "deployment-a", "global", "admin", token="admin-fixture"
        )
        self.admin = self.service.security.authenticate("admin-fixture")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.DEVNULL
        ).strip()

    def args(self, **changes):
        return {
            "alias": "demo",
            "path": str(self.repo),
            "expected_revision": self.revision,
            "confirmed": True,
            "request_id": "registration-fixture-0001",
            **changes,
        }

    def register(self, **changes):
        return self.service.dispatch(
            "code_repository_register", self.args(**changes), principal=self.admin
        )

    def test_immutable_registration_and_checkpoint_replace_are_refused(self):
        self.register()
        for table in (
            "repository_registrations",
            "repository_registration_checkpoints",
        ):
            with self.subTest(table=table), self.store.transaction() as db:
                db.execute("PRAGMA recursive_triggers=OFF")
                original = [tuple(row) for row in db.execute("SELECT * FROM " + table)]
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                    db.execute(
                        "INSERT OR REPLACE INTO " + table + " SELECT * FROM " + table
                    )
                self.assertEqual(
                    [tuple(row) for row in db.execute("SELECT * FROM " + table)],
                    original,
                )

    def test_unknown_trigger_on_registration_table_refuses_without_repair(self):
        self.register()
        with self.store.transaction() as db:
            db.execute(
                "CREATE TRIGGER foreign_registration_trigger AFTER INSERT ON repository_registrations BEGIN SELECT 1; END"
            )
        before = self.path.read_bytes()
        from palimpsest.repository_registration_migration import RegistrationSchemaError

        with self.assertRaises(RegistrationSchemaError):
            self.register(request_id="registration-fixture-0002")
        self.assertEqual(self.path.read_bytes(), before)

    def test_contract_advertises_owned_replay_and_not_mcp_discoverability(self):
        from contracts.operations import REGISTRY

        operation = REGISTRY["code_repository_register"]
        self.assertTrue(operation.idempotent)
        self.assertEqual(operation.audit_owner, "store")
        self.assertEqual(operation.error_audit, "none")
        self.assertEqual(operation.permission, "admin")

    def test_direct_call_and_service_replay_share_one_metadata_and_audit_record(self):
        from palimpsest.repository_registration import register

        first = register(self.store, **self.args(), principal=self.admin)
        self.assertEqual(self.register(), first)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM repository_registrations").fetchone()[
                    0
                ],
                1,
            )
            for table in ("code_repositories", "code_files", "memories"):
                self.assertEqual(
                    db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0
                )
        audit = self.store.audit_list(operation="code_repository_register")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["resource"], first["id"])
        self.assertNotIn(str(self.repo), json.dumps(audit))

    def test_scope_role_identity_and_changed_payload_cannot_borrow_replay(self):
        from contracts.operations import IdempotencyConflict

        self.register()
        for role, workspace in (("read-write", "global"), ("admin", "foreign")):
            token = "fixture-" + role + workspace
            self.service.security.provision(
                token, "other-deployment", workspace, role, token=token
            )
            principal = self.service.security.authenticate(token)
            with (
                self.subTest(role=role, workspace=workspace),
                self.assertRaises(PermissionError),
            ):
                self.service.dispatch(
                    "code_repository_register", self.args(), principal=principal
                )
        self.service.security.provision(
            "other-admin", "deployment-a", "global", "admin", token="other-admin"
        )
        other = self.service.security.authenticate("other-admin")
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch(
                "code_repository_register", self.args(), principal=other
            )
        with self.assertRaises(IdempotencyConflict):
            self.register(alias="different")
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM repository_registrations").fetchone()[
                    0
                ],
                1,
            )
        self.assertEqual(
            len(self.store.audit_list(operation="code_repository_register")), 1
        )

    def test_invalid_confirmation_request_and_old_head_leave_no_registration_schema(
        self,
    ):
        from contracts.operations import ContractError

        for changes in (
            {"confirmed": False},
            {"request_id": None},
            {"request_id": ""},
            {"alias": "../escape"},
            {"expected_revision": "0" * 40},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaises((ValueError, ContractError)),
            ):
                self.register(**changes)
        args = self.args()
        del args["request_id"]
        with self.assertRaises(ContractError):
            self.service.dispatch(
                "code_repository_register", args, principal=self.admin
            )
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name='repository_registrations'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.store.audit_list(operation="code_repository_register"), []
        )

    def test_atomic_audit_failure_rolls_back_schema_receipt_and_record(self):
        original = self.store.audit_event

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("SENSITIVE_AUDIT_VALUE")

        with patch.object(self.store, "audit_event", side_effect=fail) as audit:
            with self.assertRaisesRegex(RuntimeError, "SENSITIVE_AUDIT_VALUE"):
                self.register()
        self.assertEqual(audit.call_count, 1)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name='repository_registrations'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM requests WHERE request_id=?",
                    (self.args()["request_id"],),
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.store.audit_list(operation="code_repository_register"), []
        )
        self.assertEqual(self.register()["state"], "registered_not_indexed")

    def test_caller_transaction_rollback_retires_registration_and_initial_schema(self):
        with self.assertRaisesRegex(RuntimeError, "caller rollback"):
            with self.store.transaction():
                self.register()
                raise RuntimeError("caller rollback")
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name='repository_registrations'"
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.store.audit_list(operation="code_repository_register"), []
        )

    def test_ordinary_service_startup_does_not_initialize_registration_schema(self):
        before = self.path.read_bytes()
        Service(Store(self.path))
        self.assertEqual(self.path.read_bytes(), before)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name='repository_registrations'"
                ).fetchone()[0],
                0,
            )

    def test_backup_restore_admits_identity_and_original_registration_receipt(self):
        first = self.register()
        original_identity = self.store.schema_status()["database_id"]
        restored = self.root / "restored.db"
        with (
            closing(sqlite3.connect(self.path)) as source,
            closing(sqlite3.connect(restored)) as target,
        ):
            source.backup(target)
        for connection in (source, target):
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
        recovered = Store(restored)
        self.assertEqual(recovered.schema_status()["database_id"], original_identity)
        recovered_service = Service(recovered, require_principal=True)
        principal = recovered_service.security.authenticate("admin-fixture")
        self.assertEqual(
            recovered_service.dispatch(
                "code_repository_register", self.args(), principal=principal
            ),
            first,
        )
        with recovered._connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(
            len(recovered.audit_list(operation="code_repository_register")), 1
        )

    def test_schema_trigger_removal_refuses_before_git_or_mutation(self):
        self.register()
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER repository_registration_immutable_update")
        before = self.path.read_bytes()
        from palimpsest.repository_registration_migration import RegistrationSchemaError

        with patch(
            "palimpsest.repository_registration.repository_head",
            side_effect=AssertionError("git must not run"),
        ):
            with self.assertRaises(RegistrationSchemaError):
                self.register(request_id="registration-fixture-0002")
        self.assertEqual(self.path.read_bytes(), before)

    def test_alias_collision_nested_symlink_and_literal_paths_refuse(self):
        self.register()
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True)
        with self.assertRaisesRegex(ValueError, "already bound"):
            self.register(path=str(other), request_id="registration-fixture-0002")
        nested = self.repo / "nested"
        nested.mkdir()
        linked = self.root / "linked"
        linked.symlink_to(self.repo, target_is_directory=True)
        for path in (str(nested), str(linked), str(self.repo) + "/../repo"):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                self.register(
                    path=path, alias="new", request_id="registration-fixture-0003"
                )

    def test_checkpoint_identity_tampering_refuses_with_exact_triggers_restored(self):
        self.register()
        with self.store.transaction() as db:
            ddl = db.execute(
                "SELECT sql FROM sqlite_master WHERE name='repository_registration_checkpoint_immutable_update'"
            ).fetchone()[0]
            db.execute(
                "DROP TRIGGER repository_registration_checkpoint_immutable_update"
            )
            db.execute(
                "UPDATE repository_registration_checkpoints SET database_id='foreign-identity'"
            )
            db.execute(ddl)
        before = self.path.read_bytes()
        from palimpsest.repository_registration_migration import RegistrationSchemaError

        with self.assertRaises(RegistrationSchemaError):
            self.register(request_id="registration-fixture-0002")
        self.assertEqual(self.path.read_bytes(), before)

    def test_registration_and_checkpoint_update_delete_are_immutable(self):
        self.register()
        for table in (
            "repository_registrations",
            "repository_registration_checkpoints",
        ):
            column = "alias" if table == "repository_registrations" else "state"
            for sql in (
                "DELETE FROM " + table,
                "UPDATE " + table + " SET " + column + "='modified'",
            ):
                with self.subTest(sql=sql), self.store.transaction() as db:
                    before = [
                        tuple(row) for row in db.execute("SELECT * FROM " + table)
                    ]
                    with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                        db.execute(sql)
                    self.assertEqual(
                        [tuple(row) for row in db.execute("SELECT * FROM " + table)],
                        before,
                    )
