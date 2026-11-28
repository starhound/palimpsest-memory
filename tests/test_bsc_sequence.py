"""Explicit episode-position lookup; synthetic reviewed sources only."""

import tempfile
import unittest
from pathlib import Path

from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class SequenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "memory.db"
        self.store = Store(self.path)
        self.service = Service(self.store)
        self.facts = [
            remember_verified(self.store, text, "fixture")
            for text in (
                "Cedar | step:2 | Verify result",
                "Cedar | step:0 | Capture evidence",
                "Cedar | step:1 | Review candidate",
            )
        ]

    def recall(self, service=None, **kwargs):
        return (service or self.service).dispatch(
            "bsc_sequence_recall", {"episode": "Cedar", **kwargs}
        )

    def test_service_orders_explicit_steps_with_grounded_citations(self):
        result = self.recall()
        self.assertEqual([r["position"] for r in result["results"]], [0, 1, 2])
        self.assertEqual(
            [r["value"] for r in result["results"]],
            ["Capture evidence", "Review candidate", "Verify result"],
        )
        self.assertEqual(result["version"], "native-bsc-sequence-v1")
        self.assertFalse(result["exhaustive"])
        self.assertFalse(result["learned_semantics"])
        self.assertEqual(
            {r["id"] for r in result["results"]}, {f["id"] for f in self.facts}
        )
        for row in result["results"]:
            self.assertEqual(row["citation"]["fact_id"], row["id"])
            self.assertEqual(row["bsc_value_similarity"], 1.0)

    def test_explicit_rebuild_reuses_position_binding_after_read_only_restart(self):
        from unittest.mock import patch

        from palimpsest import holographic

        before = self.recall()
        rebuilt = self.service.dispatch(
            "bsc_rebuild", {"fact_ids": [f["id"] for f in self.facts]}
        )
        self.assertEqual(rebuilt["projected"], 3)
        restarted = Service(Store(self.path, read_only=True, initialize=False))
        data = self.path.read_bytes()
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            after = self.recall(restarted)
        self.assertEqual(after, before)
        self.assertEqual(
            len(
                [
                    c
                    for c in atoms.call_args_list
                    if '"native-bsc-sequence-v1","value"' in c.args[0]
                ]
            ),
            0,
            "explicit rebuild did not persist sequence value atoms",
        )
        self.assertEqual(data, self.path.read_bytes())

    def test_real_cli_existing_and_absent_database(self):
        import json
        import subprocess
        import sys

        for path, expected in (
            (self.path, True),
            (self.path.parent / "absent" / "db", False),
        ):
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "palimpsest.cli",
                    "--db",
                    str(path),
                    "bsc-sequence-recall",
                    "Cedar",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if expected:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    [r["position"] for r in json.loads(result.stdout)["results"]],
                    [0, 1, 2],
                )
            else:
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(path.parent.exists())

    def test_real_stdio_registry_call_rebuild_and_refusal(self):
        import asyncio
        import json
        import os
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
                    tools = (await session.list_tools()).tools
                    tool = next(
                        (t for t in tools if t.name == "memory_bsc_sequence_recall"),
                        None,
                    )
                    self.assertIsNotNone(tool, "sequence recall is not discoverable")
                    self.assertTrue(tool.annotations.readOnlyHint)
                    positive = await session.call_tool(tool.name, {"episode": "Cedar"})
                    self.assertFalse(positive.isError)
                    self.assertEqual(
                        [
                            r["position"]
                            for r in json.loads(positive.content[0].text)["results"]
                        ],
                        [0, 1, 2],
                    )
                    rebuilt = await session.call_tool(
                        "memory_bsc_rebuild",
                        {"fact_ids": [f["id"] for f in self.facts]},
                    )
                    self.assertFalse(rebuilt.isError)
                    self.assertEqual(
                        json.loads(rebuilt.content[0].text)["projected"], 3
                    )
                    invalid = await session.call_tool(
                        tool.name, {"episode": "Cedar", "limit": 33}
                    )
                    self.assertTrue(invalid.isError)

        asyncio.run(asyncio.wait_for(exercise(), timeout=30))

    def count(self):
        with self.store.read_connection() as db:
            return db.execute("SELECT count(*) FROM native_bsq_projection").fetchone()[
                0
            ]

    def rebuild(self):
        return self.service.dispatch(
            "bsc_rebuild", {"fact_ids": [f["id"] for f in self.facts]}
        )

    def test_position_domain_distinguishes_order_and_preserves_duplicate_alternatives(
        self,
    ):
        from palimpsest.bsc_sequence import encode

        self.assertNotEqual(
            encode("Cedar", 0, "Review")[0], encode("Cedar", 1, "Review")[0]
        )
        self.assertNotEqual(
            encode("Cedar", 0, "Review")[0], encode("Review", 0, "Cedar")[0]
        )
        extra = remember_verified(
            self.store, "Cedar | step:1 | Keep alternative", "fixture"
        )
        result = self.recall()
        self.assertEqual(result["ambiguous_positions"], [1])
        self.assertIn(extra["id"], {r["id"] for r in result["results"]})
        self.assertFalse(result["complete_sequence"])

    def test_exact_literal_format_and_no_raw_episode_inference(self):
        for content in (
            "Cedar | step:01 | Reject",
            "Cedar | step:-1 | Reject",
            "Cedar | step:256 | Reject",
            "Cedar | step:1.0 | Reject",
            "Cedar | STEP:3 | Reject",
            "cedar | step:3 | Reject",
            "Cedar | owner | Reject",
            "Cedar step three is Reject",
            "Cedar | step:3 | Reject | extra",
        ):
            remember_verified(self.store, content, "fixture")
        self.store.episode("fixture", "Cedar step three is Reject")
        self.assertEqual([r["position"] for r in self.recall()["results"]], [0, 1, 2])
        self.assertEqual(
            self.service.dispatch("bsc_sequence_recall", {"episode": "Unknown"})[
                "results"
            ],
            [],
        )

    def test_direct_and_service_invalid_fields_and_bounds_refuse(self):
        for episode in (
            "",
            " Cedar",
            "Cedar|other",
            "Cedar\nother",
            "x" * 257,
            None,
            4,
        ):
            with self.subTest(type=type(episode).__name__):
                with self.assertRaises(ValueError):
                    self.store.bsc_sequence_recall(episode)
                with self.assertRaises(ValueError):
                    self.service.dispatch("bsc_sequence_recall", {"episode": episode})
        for limit in (0, 33, True, "3"):
            with self.assertRaises(ValueError):
                self.store.bsc_sequence_recall("Cedar", limit=limit)
        with self.assertRaises(ValueError):
            self.store.bsc_sequence_recall("Cedar", prefetch="false")
        with self.assertRaises(ValueError):
            self.recall(namespace="foreign")

    def test_cached_scope_private_provenance_secret_and_prefetch_controls(self):
        from types import SimpleNamespace

        hidden = remember_verified(
            self.store,
            "Cedar | step:3 | Private",
            "fixture",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        operational = remember_verified(
            self.store,
            "Cedar | step:4 | Operational",
            "fixture",
            category="operational",
        )
        self.store.remember("Cedar | step:5 | Legacy", "fixture")
        self.store.remember("Cedar | step:6 | Secret", "fixture", category="secret")
        self.store.bsc_rebuild(
            [f["id"] for f in self.facts] + [hidden["id"], operational["id"]]
        )
        principal = SimpleNamespace(
            agent="reader", deployment="fixture", workspace="global"
        )
        self.assertEqual(
            [
                r["position"]
                for r in self.store.bsc_sequence_recall(
                    "Cedar", principal=principal, prefetch=True
                )["results"]
            ],
            [0, 1, 2],
        )
        foreign = Store(self.path, namespace="foreign", initialize=False)
        self.assertEqual(foreign.bsc_sequence_recall("Cedar")["results"], [])

    def test_forget_invalidation_joins_source_transaction_and_rollback(self):
        self.rebuild()
        self.assertEqual(self.count(), 3)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.store.transaction():
                self.store.forget(self.facts[0]["id"])
                self.assertEqual(self.count(), 2)
                raise RuntimeError("rollback")
        self.assertEqual(self.count(), 3)
        self.assertEqual(len(self.recall()["results"]), 3)
        self.store.forget(self.facts[0]["id"])
        self.assertEqual(self.count(), 2)
        self.assertEqual([r["position"] for r in self.recall()["results"]], [0, 1])

    def test_retention_clock_suppression_and_physical_deletion(self):
        from unittest.mock import patch

        fact = self.facts[0]
        self.service.research.set_retention(fact["id"], "2030-01-01T00:00:00Z")
        self.rebuild()
        self.assertEqual(self.count(), 3)
        with patch.object(self.store, "_now", return_value="2031-01-01T00:00:00Z"):
            self.assertEqual([r["position"] for r in self.recall()["results"]], [0, 1])
        self.assertEqual(self.count(), 3, "suppression is not erasure")
        self.service.research.set_retention(fact["id"], "2000-01-01T00:00:00Z")
        self.assertEqual(self.count(), 2)
        with self.store.transaction() as db:
            db.execute("DELETE FROM memories WHERE id=?", (self.facts[1]["id"],))
            self.assertEqual(self.count(), 1)

    def test_corrupt_cache_and_version_drift_fall_back_without_read_writes(self):
        from unittest.mock import patch

        from palimpsest import bsc_sequence, holographic

        before = self.recall()
        self.rebuild()
        with self.store.transaction() as db:
            db.execute("UPDATE native_bsq_projection SET binding=?", (bytes(1024),))
        with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
            self.assertEqual(self.recall(), before)
        self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute("SELECT binding FROM native_bsq_projection").fetchone()[0],
                bytes(1024),
            )
        self.rebuild()
        with patch.object(bsc_sequence, "VERSION", "native-bsc-sequence-future"):
            with patch.object(holographic, "atomic", wraps=holographic.atomic) as atoms:
                self.assertEqual(
                    [r["position"] for r in self.recall()["results"]], [0, 1, 2]
                )
            self.assertTrue(any('"value"' in c.args[0] for c in atoms.call_args_list))

    def test_partial_or_extra_schema_refuses_rebuild_and_reads_fall_back(self):
        for ddl in (
            "DROP TRIGGER native_bsq_memories_update",
            "CREATE TRIGGER extra_sequence AFTER INSERT ON native_bsq_projection BEGIN DELETE FROM native_bsq_projection; END",
        ):
            self.rebuild()
            before = self.recall()
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with self.store.transaction() as db:
                    db.execute(ddl)
                    self.assertEqual(self.recall(), before)
                    with self.assertRaisesRegex(ValueError, "incompatible"):
                        self.rebuild()
                    raise RuntimeError("rollback")

    def test_nested_source_change_during_encoding_rolls_back_all_projections(self):
        from unittest.mock import patch

        from palimpsest import bsc_sequence

        original = bsc_sequence.encode

        def changed(*args):
            self.store.forget(self.facts[0]["id"])
            return original(*args)

        with patch.object(bsc_sequence, "encode", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.rebuild()
        self.assertEqual(self.store.inspect(self.facts[0]["id"])["status"], "active")
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('native_bsc_projection','native_bsa_projection','native_bsq_projection')"
                ).fetchone()[0],
                0,
            )

    def test_late_forget_during_read_rechecks_direct_and_service_sources(self):
        from unittest.mock import patch

        from palimpsest import holographic

        original = holographic.unpermute
        for public in (False, True):
            fact = remember_verified(self.store, "Juniper | step:0 | Verify", "fixture")
            self.assertTrue(self.store.bsc_sequence_recall("Juniper")["results"])

            def changed(*args, ident=fact["id"]):
                self.store.forget(ident)
                return original(*args)

            with patch.object(holographic, "unpermute", side_effect=changed):
                result = (
                    self.service.dispatch("bsc_sequence_recall", {"episode": "Juniper"})
                    if public
                    else self.store.bsc_sequence_recall("Juniper")
                )
            self.assertEqual(result["results"], [])

    def test_failed_success_audit_rolls_back_all_projection_tables(self):
        from unittest.mock import patch

        original = self.store.audit_event

        def failed(*args, **kwargs):
            if len(args) > 4 and args[2] == "bsc_rebuild" and args[4] == "ok":
                raise RuntimeError("synthetic audit failure")
            return original(*args, **kwargs)

        with patch.object(self.store, "audit_event", side_effect=failed):
            with self.assertRaisesRegex(RuntimeError, "synthetic audit failure"):
                self.rebuild()
        with self.store.read_connection() as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name IN ('native_bsc_projection','native_bsa_projection','native_bsq_projection')"
                ).fetchone()[0],
                0,
            )

    def test_content_and_position_changes_invalidate_saved_binding(self):
        self.rebuild()
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET content=? WHERE id=?",
                ("Cedar | step:7 | Changed", self.facts[0]["id"]),
            )
            self.assertEqual(self.count(), 2)
        rows = self.recall()["results"]
        self.assertEqual([r["position"] for r in rows], [0, 1, 7])
        self.assertEqual(rows[-1]["value"], "Changed")

    def test_disposable_identity_bound_restore_and_foreign_cache_refusal(self):
        import sqlite3

        from palimpsest.bsc_sequence_projection import lookup

        self.rebuild()
        restored_path = self.path.with_name("restore.db")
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
        self.assertEqual(self.recall(Service(restored)), self.recall())
        other = Store(self.path.with_name("other.db"))
        fact = remember_verified(other, self.facts[0]["content"], "fixture")
        other.bsc_rebuild([fact["id"]])
        with self.store.read_connection() as db:
            saved = tuple(
                db.execute(
                    "SELECT * FROM native_bsq_projection WHERE fact_id=?",
                    (self.facts[0]["id"],),
                ).fetchone()
            )
        with other.transaction() as db:
            db.execute("DELETE FROM native_bsq_projection")
            db.execute(
                "INSERT INTO native_bsq_projection VALUES(?,?,?,?,?)",
                (fact["id"], *saved[1:]),
            )
        self.assertEqual(lookup(other, [fact]), {})
        self.assertEqual(
            other.bsc_sequence_recall("Cedar")["results"][0]["position"], 2
        )

    def test_authenticated_http_reader_scope_rebuild_and_forget_boundaries(self):
        import threading
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from adapters.global_http import serve
        from palimpsest.client import RemoteClient
        from palimpsest.identity import Identity

        server = serve(
            self.path.with_name("http.db"), "127.0.0.1", 0, "synthetic-sequence-token"
        )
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
                url, "synthetic-sequence-token", Identity("codex", "remote", "global")
            )
            fact = writer.remember("Cedar | step:0 | Capture evidence", "fixture:http")
            writer._request(
                "provenance_repair", {"id": fact["id"], "user_confirmed": True}
            )
            writer._request("bsc_rebuild", {"fact_ids": [fact["id"]]})
            credential = server.RequestHandlerClass.security.provision(
                "reader", "fixture", "global", "agent"
            )
            reader = RemoteClient(
                url, credential["token"], Identity("reader", "fixture", "global")
            )
            rows = reader._request("bsc_sequence_recall", {"episode": "Cedar"})[
                "results"
            ]
            self.assertEqual(rows[0]["citation"]["fact_id"], fact["id"])
            self.assertEqual(rows[0]["position"], 0)
            for operation, payload in (
                ("bsc_rebuild", {"fact_ids": [fact["id"]]}),
                ("bsc_sequence_recall", {"episode": "Cedar", "workspace": "foreign"}),
            ):
                with self.assertRaises(HTTPError) as denied:
                    reader._request(operation, payload)
                self.assertEqual(denied.exception.code, 403)
                denied.exception.close()
            writer._request("forget", {"id": fact["id"]})
            self.assertEqual(
                reader._request("bsc_sequence_recall", {"episode": "Cedar"})["results"],
                [],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())

    def test_executable_benchmark_preserves_complete_public_sequence_responses(self):
        import json
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "scripts.benchmark_bsc_sequence"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["public_responses_equal"])
        self.assertEqual(report["queries_per_arm"], 3)
        self.assertEqual(report["projected_sequence_rows"], 4)
        self.assertEqual(report["exact_position_result_sets"], 3)
        self.assertLess(
            report["arms"][1]["sequence_value_atom_calls"],
            report["arms"][0]["sequence_value_atom_calls"],
        )
        self.assertFalse(report["model_task_gain_measured"])
        self.assertEqual(report["after_forget_positions"], [0, 2])

    def test_cached_read_rechecks_source_after_inverse_permutation(self):
        from unittest.mock import patch

        from palimpsest import holographic

        self.rebuild()
        self.assertEqual(len(self.recall()["results"]), 3)
        original = holographic.unpermute
        fired = False

        def forgotten(*args):
            nonlocal fired
            if not fired:
                fired = True
                self.store.forget(self.facts[0]["id"])
            return original(*args)

        with patch.object(holographic, "unpermute", side_effect=forgotten):
            result = self.recall()
        self.assertTrue(fired)
        self.assertEqual([r["position"] for r in result["results"]], [0, 1])
        self.assertEqual(self.count(), 2)

    def test_position_upper_bound_gaps_and_bounded_output_are_not_completeness(self):
        fact = remember_verified(
            self.store, "Cedar | step:255 | Last explicit step", "fixture"
        )
        self.store.bsc_rebuild([fact["id"]])
        result = self.recall()
        self.assertEqual([r["position"] for r in result["results"]], [0, 1, 2, 255])
        self.assertFalse(result["complete_sequence"])
        bounded = self.recall(limit=2)
        self.assertEqual([r["position"] for r in bounded["results"]], [0, 1])
        self.assertFalse(bounded["exhaustive"])
