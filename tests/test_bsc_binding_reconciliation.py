"""Explicit local operator reconciliation of orphan derived bindings."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from palimpsest.bsc_binding_reconciliation import reconcile_bindings
from palimpsest.bsc_source_binding import DDL
from palimpsest.store import Store


class BindingReconciliationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "memory.db"
        self.store = Store(self.path)
        self.identity = self.store.health()["database_identity"]

    def binding(self, ident="orphan-a", identity=None, namespace=None):
        with self.store._connection(write=True) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='bsc_source_bindings_v1'"
            ).fetchone():
                db.execute(DDL)
            db.execute(
                "INSERT INTO bsc_source_bindings_v1 VALUES(?,?,?,?,?,?)",
                (
                    ident,
                    identity or self.identity,
                    namespace or self.store.namespace,
                    self.store.workspace,
                    "sensitive-source",
                    "a" * 64,
                ),
            )

    def cli(self, *extra):
        return subprocess.run(
            [
                sys.executable,
                "scripts/reconcile_bsc_bindings.py",
                "--database",
                str(self.path),
                "--expected-database-id",
                self.identity,
                "--namespace",
                self.store.namespace,
                "--workspace",
                self.store.workspace,
                "--projection-id",
                "orphan-a",
                *extra,
            ],
            env=dict(os.environ, PYTHONPATH="."),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_dry_run_is_default_existing_only_and_non_mutating(self):
        self.binding()
        before = self.digest()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["would_delete_count"], 1)
        self.assertEqual(report["deleted_count"], 0)
        self.assertEqual(
            report["rows"], [{"projection_id": "orphan-a", "classification": "orphan"}]
        )
        self.assertEqual(self.digest(), before)
        self.assertNotIn("sensitive-source", result.stdout)
        self.assertNotIn("a" * 64, result.stdout)

    def test_apply_deletes_only_selected_orphan_and_replays_after_restart(self):
        self.binding()
        self.binding("later-b")
        result = self.cli(
            "--apply", "--actor", "operator-a", "--request-id", "cleanup-a"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertFalse(receipt["dry_run"])
        self.assertEqual(receipt["deleted_count"], 1)
        self.assertTrue(receipt["absence_verified"])
        with self.store._connection() as db:
            self.assertEqual(
                [
                    r[0]
                    for r in db.execute(
                        "SELECT projection_id FROM bsc_source_bindings_v1"
                    )
                ],
                ["later-b"],
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM requests WHERE request_id='cleanup-a'"
                ).fetchone()[0],
                1,
            )
        self.binding()
        replay = self.cli(
            "--apply", "--actor", "operator-a", "--request-id", "cleanup-a"
        )
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), receipt)
        with self.store._connection() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM bsc_source_bindings_v1").fetchone()[0],
                2,
            )
        events = self.store.audit_list(operation="bsc_reconcile_bindings")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["principal"], "operator-a")
        self.assertEqual(events[0]["details"]["deleted_count"], 1)

    def test_foreign_projection_collision_is_ambiguous_and_not_deletable(self):
        foreign = Store(self.path, namespace="other")
        row = foreign.bsc_put_sequence(["review"], dimensions=256)
        self.binding(row["id"])
        result = self.cli("--projection-id", row["id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        states = {
            r["projection_id"]: r["classification"]
            for r in json.loads(result.stdout)["rows"]
        }
        self.assertEqual(states[row["id"]], "ambiguous")

    def writer(self):
        return Store(self.path, initialize=False)

    def apply(self, **kwargs):
        return reconcile_bindings(
            self.writer(),
            self.identity,
            ["orphan-a"],
            apply=True,
            actor="operator-a",
            request_id="cleanup-a",
            **kwargs,
        )

    def inventory(self):
        with self.store._connection() as db:
            return {
                table: [tuple(r) for r in db.execute("SELECT * FROM " + table)]
                for table in (
                    "bsc_source_bindings_v1",
                    "bsc_projections",
                    "requests",
                    "audit_events",
                )
            }

    def test_apply_requires_separate_permission_actor_and_key_before_missing_database_open(
        self,
    ):
        self.binding()
        before = self.digest()
        for args in (
            ("--apply",),
            ("--apply", "--actor", "a"),
            ("--actor", "a", "--request-id", "k"),
            ("--apply", "--actor", " ", "--request-id", "k"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.digest(), before)
        missing = self.path.parent / "missing.db"
        result = self.cli(
            "--database", str(missing), "--apply", "--actor", "a", "--request-id", "k"
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse(missing.exists())

    def test_identity_scope_and_mixed_selection_refuse_without_partial_deletion(self):
        self.binding()
        self.binding("ambiguous", identity="foreign-database")
        self.binding("foreign", namespace="foreign-scope")
        source = self.store.remember("Cedar review approve", "fixture")
        retained = self.store.bsc_put_sequence(
            ["review"], memory_id=source["id"], dimensions=256
        )
        before = self.inventory()
        for args in (
            ("--expected-database-id", "wrong"),
            ("--namespace", "other"),
            ("--workspace", "other"),
            ("--projection-id", "ambiguous"),
            ("--projection-id", "foreign"),
            ("--projection-id", retained["id"]),
            ("--projection-id", "not-present"),
        ):
            with self.subTest(args=args):
                result = self.cli(
                    "--apply", "--actor", "a", "--request-id", "key", *args
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr,
                    "BSC binding reconciliation refused: invalid identity, schema, target or request.\n",
                )
                self.assertEqual(self.inventory(), before)

    def test_replay_binding_conflicts_and_operation_collision_do_not_delete_later_rows(
        self,
    ):
        self.binding()
        first = self.apply()
        self.binding()
        before = self.inventory()
        for kwargs in (
            {"actor": "other"},
            {"projection_ids": ["different"]},
            {"namespace": "other"},
            {"workspace": "other"},
        ):
            args = dict(actor="operator-a", request_id="cleanup-a", apply=True)
            args.update(
                {
                    k: v
                    for k, v in kwargs.items()
                    if k not in {"projection_ids", "namespace", "workspace"}
                }
            )
            store = Store(
                self.path,
                initialize=False,
                namespace=kwargs.get("namespace", self.store.namespace),
                workspace=kwargs.get("workspace", self.store.workspace),
            )
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                reconcile_bindings(
                    store,
                    self.identity,
                    kwargs.get("projection_ids", ["orphan-a"]),
                    **args,
                )
        with self.assertRaises(ValueError):
            self.writer().bsc_purge_expired(request_id="cleanup-a")
        self.assertEqual(self.apply(), first)
        self.assertEqual(self.inventory(), before)

    def test_schema_absence_and_corruption_never_create_or_certify_cleanup(self):
        before = self.digest()
        preview = self.cli()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["binding_table"], "absent")
        self.assertEqual(
            self.cli("--apply", "--actor", "a", "--request-id", "k").returncode, 2
        )
        self.assertEqual(self.digest(), before)
        with self.store._connection(write=True) as db:
            db.execute("CREATE TABLE bsc_source_bindings_v1 (sensitive TEXT)")
        before = self.digest()
        for args in ((), ("--apply", "--actor", "a", "--request-id", "k")):
            self.assertEqual(self.cli(*args).returncode, 2)
            self.assertEqual(self.digest(), before)

    def test_core_schema_tampering_refuses_before_mutation(self):
        self.binding()
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_projections")
        before = self.digest()
        self.assertEqual(
            self.cli("--apply", "--actor", "a", "--request-id", "k").returncode, 2
        )
        self.assertEqual(self.digest(), before)

    def test_preview_then_recreated_projection_is_rechecked_at_apply(self):
        source = self.store.remember("Cedar review approve", "fixture")
        row = self.store.bsc_put_sequence(
            ["review"], memory_id=source["id"], dimensions=256
        )
        with self.store._connection(write=True) as db:
            snapshot = dict(
                db.execute(
                    "SELECT * FROM bsc_projections WHERE id=?", (row["id"],)
                ).fetchone()
            )
            db.execute("DELETE FROM bsc_projections WHERE id=?", (row["id"],))
        preview_store = Store(self.path, read_only=True, initialize=False)
        preview = reconcile_bindings(preview_store, self.identity, [row["id"]])
        self.assertEqual(preview["would_delete_count"], 1)
        with self.store._connection(write=True) as db:
            columns = list(snapshot)
            db.execute(
                "INSERT INTO bsc_projections ("
                + ",".join(columns)
                + ") VALUES ("
                + ",".join("?" for _ in columns)
                + ")",
                tuple(snapshot.values()),
            )
        before = self.inventory()
        with self.assertRaisesRegex(ValueError, "all selected bindings"):
            reconcile_bindings(
                self.writer(),
                self.identity,
                [row["id"]],
                apply=True,
                actor="a",
                request_id="k",
            )
        self.assertEqual(self.inventory(), before)

    def test_request_append_failure_rolls_back_deletion_and_audit(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        original = store._save_idempotent_result

        def fail(*args):
            original(*args)
            raise RuntimeError("synthetic receipt fault")

        with (
            patch.object(store, "_save_idempotent_result", fail),
            self.assertRaises(RuntimeError),
        ):
            reconcile_bindings(
                store,
                self.identity,
                ["orphan-a"],
                apply=True,
                actor="a",
                request_id="k",
            )
        self.assertEqual(self.inventory(), before)

    def test_audit_append_failure_rolls_back_deletion_receipt_and_audit(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        original = store.audit_event
        calls = []

        def fail(*args):
            calls.append(True)
            original(*args)
            raise RuntimeError("synthetic sensitive audit fault")

        with patch.object(store, "audit_event", fail), self.assertRaises(RuntimeError):
            reconcile_bindings(
                store,
                self.identity,
                ["orphan-a"],
                apply=True,
                actor="a",
                request_id="k",
            )
        self.assertEqual(calls, [True])
        self.assertEqual(self.inventory(), before)

    def test_final_readback_detects_late_binding_recreation_and_rolls_back(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        original = store.audit_event

        # Use the SAME transaction owner for injected post-audit corruption.
        def recreate_in_transaction(*args):
            result = original(*args)
            with store._connection(write=True) as db:
                db.execute(
                    "INSERT INTO bsc_source_bindings_v1 VALUES(?,?,?,?,?,?)",
                    (
                        "orphan-a",
                        self.identity,
                        store.namespace,
                        store.workspace,
                        "sensitive-source",
                        "a" * 64,
                    ),
                )
            return result

        with (
            patch.object(store, "audit_event", recreate_in_transaction),
            self.assertRaisesRegex(ValueError, "not retained"),
        ):
            reconcile_bindings(
                store,
                self.identity,
                ["orphan-a"],
                apply=True,
                actor="a",
                request_id="k",
            )
        self.assertEqual(self.inventory(), before)

    def test_outer_rollback_preserves_all_state(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        with self.assertRaises(RuntimeError), store.transaction():
            reconcile_bindings(
                store,
                self.identity,
                ["orphan-a"],
                apply=True,
                actor="a",
                request_id="k",
            )
            raise RuntimeError("outer rollback")
        self.assertEqual(self.inventory(), before)

    def test_concurrent_cli_replays_resolve_every_future_exactly_once(self):
        self.binding()
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(self.cli, "--apply", "--actor", "a", "--request-id", "k")
                for _ in range(4)
            ]
            results = [future.result(timeout=40) for future in futures]
        self.assertEqual(len(results), 4)
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            all(
                json.loads(result.stdout) == json.loads(results[0].stdout)
                for result in results
            )
        )
        self.assertEqual(
            len(self.store.audit_list(operation="bsc_reconcile_bindings")), 1
        )
        self.assertEqual(len(self.inventory()["requests"]), 1)
        self.assertEqual(self.inventory()["bsc_source_bindings_v1"], [])

    def test_direct_bounds_boolean_and_existing_only_guards(self):
        self.binding()
        readonly = Store(self.path, read_only=True, initialize=False)
        before = self.inventory()
        for targets in ([], ["x"] * 101, [""], [1], ["x" * 513], "orphan-a"):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                reconcile_bindings(readonly, self.identity, targets)
        for identity in (None, "", "x" * 129):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                reconcile_bindings(readonly, identity, ["orphan-a"])
        for store, kwargs in (
            (self.store, {"apply": True, "actor": "a", "request_id": "k"}),
            (readonly, {"apply": True, "actor": "a", "request_id": "k"}),
            (readonly, {"apply": 1}),
            (readonly, {"actor": "a"}),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                reconcile_bindings(store, self.identity, ["orphan-a"], **kwargs)
        result = reconcile_bindings(
            self.writer(),
            self.identity,
            ["orphan-a", "orphan-a"],
            apply=True,
            actor="a",
            request_id="k",
        )
        self.assertEqual(result["deleted_count"], 1)
        self.assertEqual(len(before["bsc_source_bindings_v1"]), 1)

    def test_cli_audit_failure_has_fixed_diagnostic_no_partial_counts_and_recovers(
        self,
    ):
        self.binding()
        before = self.inventory()
        spec = importlib.util.spec_from_file_location(
            "reconcile_cli", "scripts/reconcile_bsc_bindings.py"
        )
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        arguments = [
            "--database",
            str(self.path),
            "--expected-database-id",
            self.identity,
            "--namespace",
            self.store.namespace,
            "--workspace",
            self.store.workspace,
            "--projection-id",
            "orphan-a",
            "--apply",
            "--actor",
            "a",
            "--request-id",
            "k",
        ]
        original = Store.audit_event
        calls = []

        def fail(store, *args):
            calls.append(True)
            original(store, *args)
            raise RuntimeError("synthetic-private-audit-value")

        output, error = io.StringIO(), io.StringIO()
        with (
            patch.object(Store, "audit_event", fail),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            code = cli.main(arguments)
        self.assertEqual(code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(
            error.getvalue(),
            "BSC binding reconciliation refused: invalid identity, schema, target or request.\n",
        )
        self.assertEqual(calls, [True])
        self.assertEqual(self.inventory(), before)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(arguments), 0)
        self.assertEqual(
            len(self.store.audit_list(operation="bsc_reconcile_bindings")), 1
        )

    def test_final_recheck_refuses_projection_created_by_late_audit_hook(self):
        source = self.store.remember("Cedar review approve", "fixture")
        row = self.store.bsc_put_sequence(
            ["review"], memory_id=source["id"], dimensions=256
        )
        with self.store._connection(write=True) as db:
            snapshot = dict(
                db.execute(
                    "SELECT * FROM bsc_projections WHERE id=?", (row["id"],)
                ).fetchone()
            )
            db.execute("DELETE FROM bsc_projections WHERE id=?", (row["id"],))
        before = self.inventory()
        store = self.writer()
        original = store.audit_event

        def late_projection(*args):
            result = original(*args)
            with store._connection(write=True) as db:
                columns = list(snapshot)
                db.execute(
                    "INSERT INTO bsc_projections ("
                    + ",".join(columns)
                    + ") VALUES ("
                    + ",".join("?" for _ in columns)
                    + ")",
                    tuple(snapshot.values()),
                )
            return result

        with (
            patch.object(store, "audit_event", late_projection),
            self.assertRaisesRegex(ValueError, "not retained"),
        ):
            reconcile_bindings(
                store, self.identity, [row["id"]], apply=True, actor="a", request_id="k"
            )
        self.assertEqual(self.inventory(), before)

    def test_real_producer_orphan_cleanup_preserves_source_and_unselected_binding(self):
        source = self.store.remember("Cedar review approve", "fixture")
        first = self.store.bsc_put_sequence(
            ["review"], memory_id=source["id"], dimensions=256
        )
        second = self.store.bsc_put_sequence(
            ["approve"], memory_id=source["id"], dimensions=256
        )
        with self.store._connection(write=True) as db:
            source_before = tuple(
                db.execute(
                    "SELECT * FROM memories WHERE id=?", (source["id"],)
                ).fetchone()
            )
            db.execute("DELETE FROM bsc_projections WHERE id=?", (first["id"],))
        result = reconcile_bindings(
            self.writer(),
            self.identity,
            [first["id"]],
            apply=True,
            actor="a",
            request_id="k",
        )
        self.assertEqual(result["deleted_count"], 1)
        with self.store._connection() as db:
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT * FROM memories WHERE id=?", (source["id"],)
                    ).fetchone()
                ),
                source_before,
            )
            self.assertIsNotNone(
                db.execute(
                    "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                    (second["id"],),
                ).fetchone()
            )
            self.assertIsNotNone(
                db.execute(
                    "SELECT 1 FROM bsc_projections WHERE id=?", (second["id"],)
                ).fetchone()
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                    (first["id"],),
                ).fetchone()
            )

    def test_discarded_delete_refuses_without_receipt_or_partial_mutations(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        with store.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER discard_binding BEFORE DELETE ON bsc_source_bindings_v1 BEGIN SELECT RAISE(IGNORE); END"
            )
            with self.assertRaisesRegex(ValueError, "not retained"):
                reconcile_bindings(
                    store,
                    self.identity,
                    ["orphan-a"],
                    apply=True,
                    actor="a",
                    request_id="k",
                )
        self.assertEqual(self.inventory(), before)

    def test_changed_saved_receipt_refuses_and_rolls_back(self):
        self.binding()
        store = self.writer()
        before = self.inventory()
        original = store._save_idempotent_result

        def wrong_receipt(db, key, operation, payload_hash, result):
            original(db, key, operation, payload_hash, dict(result, deleted_count=0))

        with (
            patch.object(store, "_save_idempotent_result", wrong_receipt),
            self.assertRaisesRegex(ValueError, "receipt not retained"),
        ):
            reconcile_bindings(
                store,
                self.identity,
                ["orphan-a"],
                apply=True,
                actor="a",
                request_id="k",
            )
        self.assertEqual(self.inventory(), before)

    def test_historical_replay_still_requires_optional_schema_admission(self):
        self.binding()
        self.apply()
        with self.store._connection(write=True) as db:
            db.execute("DROP TABLE bsc_source_bindings_v1")
            db.execute("CREATE TABLE bsc_source_bindings_v1 (sensitive TEXT)")
        before = self.digest()
        result = self.cli(
            "--apply", "--actor", "operator-a", "--request-id", "cleanup-a"
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.digest(), before)
