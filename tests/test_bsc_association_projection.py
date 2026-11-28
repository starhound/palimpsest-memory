"""Persistent literal-role projection; real public operations and synthetic sources."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import holographic
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class AssociationProjectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.fact = remember_verified(self.store, "Cedar | owner | Mira", "fixture")

    def recall(self, service=None):
        return (service or self.service).dispatch(
            "bsc_association_recall", {"subject": "Cedar", "relation": "owner"}
        )

    def test_explicit_public_rebuild_reuses_bound_value_after_read_only_restart(self):
        before = self.recall()
        self.assertEqual(before["results"][0]["value"], "Mira")
        rebuilt = self.service.dispatch("bsc_rebuild", {"fact_ids": [self.fact["id"]]})
        self.assertEqual(rebuilt["projected"], 1)
        restarted = Service(Store(self.path, read_only=True, initialize=False))
        data = self.path.read_bytes()
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            after = self.recall(restarted)
        self.assertEqual(after, before)
        value_atoms = [c for c in atoms.call_args_list if '"value"' in c.args[0]]
        self.assertEqual(
            len(value_atoms), 0, "rebuild did not persist the role-bound value"
        )
        self.assertEqual(data, self.path.read_bytes())

    def projected_count(self):
        with self.store.read_connection() as db:
            return db.execute("SELECT count(*) FROM native_bsa_projection").fetchone()[
                0
            ]

    def test_forget_and_rollback_invalidate_in_same_transaction(self):
        self.store.bsc_rebuild([self.fact["id"]])
        self.assertEqual(self.projected_count(), 1)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store.transaction():
                self.store.forget(self.fact["id"])
                self.assertEqual(self.projected_count(), 0)
                raise RuntimeError("rollback")
        self.assertEqual(self.projected_count(), 1)
        self.assertTrue(self.recall()["results"])
        self.store.forget(self.fact["id"])
        self.assertEqual(self.projected_count(), 0)
        self.assertEqual(self.recall()["results"], [])

    def test_retention_and_physical_delete_remove_projection(self):
        self.store.bsc_rebuild([self.fact["id"]])
        self.service.research.set_retention(self.fact["id"], "2000-01-01T00:00:00Z")
        self.assertEqual(self.projected_count(), 0)
        self.assertEqual(self.recall()["results"], [])
        with self.store.transaction() as db:
            db.execute("DELETE FROM retention WHERE fact_id=?", (self.fact["id"],))
        self.store.bsc_rebuild([self.fact["id"]])
        self.assertEqual(self.projected_count(), 1)
        with self.store.transaction() as db:
            db.execute("DELETE FROM memories WHERE id=?", (self.fact["id"],))
            self.assertEqual(self.projected_count(), 0)

    def test_clock_expiry_suppresses_but_does_not_claim_erasure(self):
        self.service.research.set_retention(self.fact["id"], "2030-01-01T00:00:00Z")
        self.store.bsc_rebuild([self.fact["id"]])
        self.assertTrue(self.recall()["results"])
        with patch.object(self.store, "_now", return_value="2031-01-01T00:00:00Z"):
            self.assertEqual(self.recall()["results"], [])
        self.assertEqual(self.projected_count(), 1)

    def test_corrupt_payload_falls_back_without_repairing(self):
        before = self.recall()
        self.store.bsc_rebuild([self.fact["id"]])
        with self.store.transaction() as db:
            db.execute("UPDATE native_bsa_projection SET binding=?", (bytes(1024),))
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            after = self.recall()
        self.assertEqual(after, before)
        self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT binding FROM native_bsa_projection").fetchone()[0],
                bytes(1024),
            )

    def test_missing_or_unknown_trigger_refuses_rebuild_without_auto_repair(self):
        for ddl in (
            "DROP TRIGGER native_bsa_memories_update",
            "CREATE TRIGGER discard_association AFTER INSERT ON native_bsa_projection BEGIN DELETE FROM native_bsa_projection; END",
        ):
            with self.subTest(ddl=ddl):
                self.store.bsc_rebuild([self.fact["id"]])
                before = self.recall()
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    with self.store.transaction() as db:
                        db.execute(ddl)
                        self.assertEqual(self.recall(), before)
                        with self.assertRaisesRegex(ValueError, "incompatible"):
                            self.store.bsc_rebuild([self.fact["id"]])
                        raise RuntimeError("rollback")

    def test_changed_content_and_policy_identity_cannot_reuse_saved_binding(self):
        from palimpsest import bsc_association

        self.store.bsc_rebuild([self.fact["id"]])
        with patch.object(bsc_association, "VERSION", "native-bsc-association-future"):
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                rows = self.recall()["results"]
            self.assertEqual(rows[0]["value"], "Mira")
            self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Cedar | owner | Tess", self.fact["id"]),
            )
            self.assertEqual(self.projected_count(), 0)
        # Explicit-confirmation fixture is verified without a bound source hash.
        # The cache must not retain the old value even on this low-level mutation.
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            rows = self.recall()["results"]
        self.assertEqual([r["value"] for r in rows], ["Tess"])
        self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))

    def test_nested_source_change_during_role_encoding_rolls_back_all_projection_writes(
        self,
    ):
        original = holographic.atomic

        def changed(symbol, *args):
            self.store.forget(self.fact["id"])
            return original(symbol, *args)

        with patch.object(holographic, "atomic", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.service.dispatch("bsc_rebuild", {"fact_ids": [self.fact["id"]]})
        self.assertEqual(self.store.inspect(self.fact["id"])["status"], "active")
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('native_bsc_projection','native_bsa_projection')"
                ).fetchone()[0],
                0,
            )

    def test_failed_success_audit_rolls_back_both_projection_tables(self):
        original = self.store.audit_event

        def failed(*args, **kwargs):
            if len(args) > 4 and args[2] == "bsc_rebuild" and args[4] == "ok":
                raise RuntimeError("synthetic audit failure")
            return original(*args, **kwargs)

        with patch.object(self.store, "audit_event", side_effect=failed):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self.service.dispatch("bsc_rebuild", {"fact_ids": [self.fact["id"]]})
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('native_bsc_projection','native_bsa_projection')"
                ).fetchone()[0],
                0,
            )

    def test_disposable_identity_bound_backup_restore_and_foreign_identity_refusal(
        self,
    ):
        import sqlite3

        from palimpsest.bsc_association_projection import lookup

        self.store.bsc_rebuild([self.fact["id"]])
        restored_path = self.path.with_name("restored.db")
        source, destination = sqlite3.connect(self.path), sqlite3.connect(restored_path)
        try:
            source.backup(destination)
        finally:
            source.close()
            destination.close()
        restored = Store(restored_path, initialize=False)
        self.assertEqual(
            restored.schema_status()["database_id"],
            self.store.schema_status()["database_id"],
        )
        with restored.read_connection() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            self.assertEqual(self.recall(Service(restored)), self.recall())
        self.assertFalse(any('"value"' in c.args[0] for c in atoms.call_args_list))
        other = Store(self.path.with_name("other.db"))
        fact = remember_verified(other, self.fact["content"], "fixture")
        other.bsc_rebuild([fact["id"]])
        with self.store.read_connection() as db:
            saved = tuple(db.execute("SELECT * FROM native_bsa_projection").fetchone())
        with other.transaction() as db:
            db.execute("DELETE FROM native_bsa_projection")
            db.execute(
                "INSERT INTO native_bsa_projection VALUES(?,?,?,?,?)",
                (fact["id"], *saved[1:]),
            )
        self.assertEqual(lookup(other, [fact]), {})
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            rows = Service(other).dispatch(
                "bsc_association_recall", {"subject": "Cedar", "relation": "owner"}
            )["results"]
        self.assertEqual(rows[0]["value"], "Mira")
        self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))

    def test_cached_private_foreign_legacy_and_prefetch_controls(self):
        from types import SimpleNamespace

        hidden = remember_verified(
            self.store,
            "Cedar | owner | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        operational = remember_verified(
            self.store, "Cedar | owner | Operations", "fixture", category="operational"
        )
        self.store.remember("Cedar | owner | Legacy", "fixture")
        self.store.remember("Cedar | owner | Secret", "fixture", category="secret")
        self.store.bsc_rebuild([self.fact["id"], hidden["id"], operational["id"]])
        reader = SimpleNamespace(
            agent="reader", deployment="fixture", workspace="global"
        )
        rows = self.store.bsc_association_recall(
            "Cedar", "owner", principal=reader, prefetch=True
        )["results"]
        self.assertEqual([r["value"] for r in rows], ["Mira"])
        foreign = Store(self.path, namespace="foreign", initialize=False)
        self.assertEqual(
            foreign.bsc_association_recall("Cedar", "owner")["results"], []
        )

    def test_real_stdio_and_cli_reuse_persisted_value(self):
        import asyncio
        import json
        import os
        import subprocess
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def exercise():
            server = StdioServerParameters(
                command=sys.executable,
                args=[
                    str(Path(__file__).parents[1] / "adapters/palimpsest_mcp.py"),
                    "--db",
                    str(self.path),
                ],
                env={k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ},
            )
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    names = {t.name for t in (await session.list_tools()).tools}
                    self.assertTrue(
                        {"memory_bsc_rebuild", "memory_bsc_association_recall"} <= names
                    )
                    rebuilt = await session.call_tool(
                        "memory_bsc_rebuild", {"fact_ids": [self.fact["id"]]}
                    )
                    self.assertFalse(rebuilt.isError)
                    self.assertEqual(
                        json.loads(rebuilt.content[0].text)["projected"], 1
                    )
                    recalled = await session.call_tool(
                        "memory_bsc_association_recall",
                        {"subject": "Cedar", "relation": "owner"},
                    )
                    self.assertFalse(recalled.isError)
                    self.assertEqual(
                        json.loads(recalled.content[0].text)["results"][0]["value"],
                        "Mira",
                    )

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))
        self.assertEqual(self.projected_count(), 1)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.path),
                "bsc-association-recall",
                "Cedar",
                "owner",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["results"][0]["id"], self.fact["id"])

    def test_authenticated_http_rebuild_then_reader_recall_forget_and_scope_refusal(
        self,
    ):
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        path = self.path.with_name("http.db")
        server = serve(path, "127.0.0.1", 0, "synthetic-association-projection-token")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with self.assertRaises(HTTPError) as denied:
                with urlopen(url + "/v1/health", timeout=5):
                    self.fail("unauthenticated read")
            self.assertEqual(denied.exception.code, 401)
            denied.exception.close()
            writer = RemoteClient(
                url,
                "synthetic-association-projection-token",
                Identity("codex", "remote", "global"),
            )
            fact = writer.remember("Cedar | owner | Mira", "synthetic:http")
            writer._request(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            args = {"subject": "Cedar", "relation": "owner"}
            before = writer._request("bsc_association_recall", args)
            self.assertEqual(
                writer._request("bsc_rebuild", {"fact_ids": [fact["id"]]})["projected"],
                1,
            )
            stored = Store(path, read_only=True, initialize=False)
            with stored.read_connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM native_bsa_projection").fetchone()[
                        0
                    ],
                    1,
                )
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "agent"
            )
            reader = RemoteClient(
                url, credential["token"], Identity("reader", "fixture", "global")
            )
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                after = reader._request("bsc_association_recall", args)
            self.assertEqual(after, before)
            self.assertFalse(any('"value"' in c.args[0] for c in atoms.call_args_list))
            for operation, payload in (
                ("bsc_rebuild", {"fact_ids": [fact["id"]]}),
                ("bsc_association_recall", dict(args, namespace="foreign")),
            ):
                with self.assertRaises(HTTPError) as denied:
                    reader._request(operation, payload)
                self.assertEqual(denied.exception.code, 403)
                denied.exception.close()
            writer._request("forget", {"id": fact["id"]})
            self.assertEqual(
                reader._request("bsc_association_recall", args)["results"], []
            )
            with stored.read_connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM native_bsa_projection").fetchone()[
                        0
                    ],
                    0,
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_executable_projection_benchmark_preserves_complete_public_responses(self):
        import json
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "scripts.benchmark_bsc_association_projection"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["public_responses_equal"])
        self.assertEqual(report["projected_literal_rows"], 3)
        self.assertEqual(report["queries_per_arm"], 4)
        # The fourth query has no literal match and encodes no role atoms.
        self.assertEqual([a["atomic_calls"] for a in report["arms"]], [9, 6])
        self.assertEqual(report["lifecycle_after_forget"], [])
        self.assertFalse(report["model_task_gain_measured"])
