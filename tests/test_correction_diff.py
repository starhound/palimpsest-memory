"""Public correction-history literal field-diff contract."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.identity import Identity
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified


class CorrectionDiffTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "PALIMPSEST_EMBEDDING_ENABLED": "0",
                "PALIMPSEST_MEMORY_BACKEND": "deterministic",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "memory.sqlite3"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.actor = Identity("reviewer", "deploy", "w")
        self.service = Service(self.store, require_principal=True)

    def pair(
        self, old="Project timeout is 30 seconds", new="Project timeout is 45 seconds"
    ):
        before = remember_verified(
            self.store, old, "user:original", t_valid="2026-01-01T00:00:00Z"
        )
        after = self.service.dispatch(
            "correct",
            {
                "id": before["id"],
                "content": new,
                "source": "user:correction",
                "t_valid": "2026-02-01T00:00:00Z",
                "request_id": "diff-correction",
            },
            principal=self.actor,
        )
        return before, after

    def history(self, ident):
        return self.service.dispatch(
            "correction_history", {"id": ident}, principal=self.actor
        )

    def test_public_history_distinguishes_content_and_validity_fields(self):
        before, after = self.pair()
        event = self.history(after["id"])["events"][0]
        self.assertIn(
            "field_diff", event, "public history omits the field-level correction diff"
        )
        diff = event["field_diff"]
        self.assertEqual(diff["version"], "correction-field-diff-v1")
        self.assertEqual(diff["basis"], "current-stored-revisions")
        self.assertEqual(diff["status"], "available")
        self.assertEqual(list(diff["fields"]), ["content", "t_valid", "t_invalid"])
        content = diff["fields"]["content"]
        self.assertEqual(content["old"], "30")
        self.assertEqual(content["new"], "45")
        self.assertEqual(content["prefix_chars"], len("Project timeout is "))
        self.assertFalse(content["truncated"])
        self.assertEqual(
            diff["fields"]["t_valid"],
            {"old": before["t_valid"], "new": after["t_valid"]},
        )
        self.assertEqual(
            diff["fields"]["t_invalid"], {"old": after["t_valid"], "new": None}
        )

    def test_large_multibyte_replacement_has_deterministic_utf8_bounds(self):
        before, after = self.pair("文" * 2000, "🙂" * 2000)
        first = self.history(after["id"])["events"][0]["field_diff"]
        self.assertEqual(first, self.history(before["id"])["events"][0]["field_diff"])
        content = first["fields"]["content"]
        self.assertLessEqual(
            len(content["old"].encode()), 512, "old excerpt exceeds byte bound"
        )
        self.assertLessEqual(len(content["new"].encode()), 512)
        self.assertEqual(content["old"], "文" * 170)
        self.assertEqual(content["new"], "🙂" * 128)
        self.assertTrue(content["truncated"])
        self.assertEqual(content["old_omitted_bytes"], 6000 - 510)
        self.assertEqual(content["new_omitted_bytes"], 8000 - 512)

    def test_deleted_and_excluded_revision_payloads_are_not_diffable(self):
        before, after = self.pair()
        self.assertEqual(
            self.history(after["id"])["events"][0]["field_diff"]["status"], "available"
        )
        self.store.forget(after["id"], principal=self.actor)
        diff = self.history(after["id"])["events"][0]["field_diff"]
        self.assertEqual(
            diff["status"], "unavailable", "deleted payload still exposed by field diff"
        )
        self.assertEqual(diff["fields"], {})
        for category in (
            "secret",
            "prompt_injection",
            "do_not_remember",
            "deleted",
            "query_negative",
        ):
            with self.subTest(category=category):
                with self.store._connection(write=True) as db:
                    db.execute(
                        "UPDATE memories SET status='superseded',category=? WHERE id=?",
                        (category, before["id"]),
                    )
                    db.execute(
                        "UPDATE memories SET status='active',category='general' WHERE id=?",
                        (after["id"],),
                    )
                self.assertEqual(
                    self.history(after["id"])["events"][0]["field_diff"]["fields"], {}
                )

    def test_retention_expiry_suppresses_both_sides_without_a_payload_reason(self):
        before, after = self.pair()
        with self.store._connection(write=True) as db:
            db.execute(
                "INSERT INTO retention(fact_id,expires_at,policy) VALUES(?,?,?)",
                (before["id"], "2026-03-01T00:00:00Z", "fixture"),
            )
        diff = self.history(after["id"])["events"][0]["field_diff"]
        self.assertEqual(
            diff["status"], "unavailable", "expired payload still exposed by field diff"
        )
        self.assertEqual(diff["fields"], {})
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE retention SET expires_at='invalid' WHERE fact_id=?",
                (before["id"],),
            )
        self.assertEqual(
            self.history(after["id"])["events"][0]["field_diff"]["status"],
            "unavailable",
        )

    def test_metadata_changes_are_distinct_and_bounded_not_event_snapshots(self):
        _before, after = self.pair()
        with self.store._connection(write=True) as db:
            original = [
                dict(row) for row in db.execute("SELECT * FROM correction_events")
            ]
            db.execute(
                "UPDATE memories SET category=?,visibility='workspace' WHERE id=?",
                ("研" * 2000, after["id"]),
            )
        diff = self.history(after["id"])["events"][0]["field_diff"]
        self.assertEqual(
            list(diff["fields"]),
            ["content", "category", "visibility", "t_valid", "t_invalid"],
        )
        category = diff["fields"]["category"]
        self.assertLessEqual(
            len(category["new"].encode()), 512, "metadata exceeds byte bound"
        )
        self.assertEqual(category["old"], "general")
        self.assertTrue(category["truncated"])
        self.assertEqual(
            diff["fields"]["visibility"], {"old": "global", "new": "workspace"}
        )
        with self.store._connection() as db:
            self.assertEqual(
                [dict(row) for row in db.execute("SELECT * FROM correction_events")],
                original,
            )

    def test_private_or_missing_predecessor_has_no_events_counts_or_excerpts(self):
        before, after = self.pair()
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET visibility='private',owner_agent='other',owner_deployment='other' WHERE id=?",
                (before["id"],),
            )
        for history in (
            self.history(after["id"]),
            self.store.correction_history(after["id"], principal=self.actor),
        ):
            self.assertEqual(history["events"], [])
            self.assertEqual(history["event_count"], 0)
            self.assertFalse(history["truncated"])
            self.assertNotIn(before["content"], json.dumps(history))
        with self.assertRaises(ValueError):
            self.history(before["id"])
        with self.store._connection(write=True) as db:
            db.execute("DELETE FROM memories WHERE id=?", (before["id"],))
        self.assertEqual(self.history(after["id"])["events"], [])
        self.assertEqual(self.history(after["id"])["event_count"], 0)

    def test_history_limit_only_computes_returned_diffs_and_does_not_write(self):
        from palimpsest import correction_diff

        before, after = self.pair()
        last = self.service.dispatch(
            "correct",
            {
                "id": after["id"],
                "content": "Project timeout is 60 seconds",
                "source": "user:third",
                "request_id": "third-correction",
            },
            principal=self.actor,
        )
        with self.store._connection() as db:
            snapshot = list(db.iterdump())
        with patch.object(
            correction_diff, "field_diff", wraps=correction_diff.field_diff
        ) as diff:
            report = self.service.dispatch(
                "correction_history",
                {"id": last["id"], "limit": 1},
                principal=self.actor,
            )
        self.assertEqual(diff.call_count, 1)
        self.assertEqual(report["event_count"], 2)
        self.assertTrue(report["truncated"])
        self.assertEqual(len(report["events"]), 1)
        self.assertEqual(report["events"][0]["old_fact_id"], before["id"])
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), snapshot)

    def test_unchanged_content_has_only_literal_validity_diff(self):
        _before, after = self.pair(
            "Literal case and roles stay ordered", "Literal case and roles stay ordered"
        )
        diff = self.history(after["id"])["events"][0]["field_diff"]
        self.assertNotIn("content", diff["fields"])
        self.assertEqual(list(diff["fields"]), ["t_valid", "t_invalid"])

    def test_later_payload_changes_do_not_impersonate_event_bound_content(self):
        before, after = self.pair()
        for target in (before, after):
            with self.subTest(target=target["id"]):
                with self.store._connection(write=True) as db:
                    db.execute(
                        "UPDATE memories SET content=? WHERE id=?",
                        ("Unattested later payload", target["id"]),
                    )
                diff = self.history(after["id"])["events"][0]["field_diff"]
                self.assertEqual(
                    diff["status"],
                    "unavailable",
                    "unbound later content impersonates correction evidence",
                )
                self.assertEqual(diff["fields"], {})
                with self.store._connection(write=True) as db:
                    db.execute(
                        "UPDATE memories SET content=? WHERE id=?",
                        (target["content"], target["id"]),
                    )


class CorrectionDiffTransportTests(unittest.TestCase):
    def test_authenticated_mcp_http_and_cli_preserve_diff_and_refusals(self):
        import subprocess
        import sys
        import threading
        import time
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import serve
        from tests import test_hermes_bsc_sequence as sequence

        fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        old = remember_verified(
            fixture.store,
            "Synthetic budget is 30 units",
            "synthetic:original",
            t_valid="2026-01-01T00:00:00Z",
        )
        new = fixture.service.dispatch(
            "correct",
            {
                "id": old["id"],
                "content": "Synthetic budget is 45 units",
                "source": "synthetic:correct",
                "request_id": "transport-diff",
                "t_valid": "2026-02-01T00:00:00Z",
            },
            principal=fixture.actor,
        )
        provider = fixture.provider("correction-history-reader")
        self.assertTrue(provider._ready)
        tools = provider._rpc("tools/list", {}, retry=False)
        self.assertIn("memory_correction_history", {t["name"] for t in tools["tools"]})
        start = time.monotonic()
        mcp = json.loads(
            provider.handle_tool_call("memory_correction_history", {"id": new["id"]})
        )
        elapsed_ms = (time.monotonic() - start) * 1000
        self.assertNotIn("error", mcp)
        expected = mcp["events"][0]["field_diff"]
        self.assertEqual(expected["fields"]["content"]["new"], "45")
        with patch.dict(os.environ, {"PALIMPSEST_NAMESPACE": "native-sequence"}):
            server = serve(
                fixture.path,
                "127.0.0.1",
                0,
                "fixture-reader",
                agent="reader",
                deployment="synthetic",
                workspace="pilot",
            )
        thread = threading.Thread(target=server.serve_forever)
        thread.start()

        def stop():
            server.shutdown()
            thread.join(10)
            server.server_close()
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"

        def http(args, token="fixture-reader"):
            request = Request(
                url,
                data=json.dumps(
                    {"operation": "correction_history", "args": args}
                ).encode(),
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                },
            )
            with urlopen(request, timeout=5) as response:
                return json.loads(response.read())["result"]

        self.assertEqual(http({"id": new["id"]})["events"][0]["field_diff"], expected)
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PALIMPSEST_", "LANGFUSE_", "REMOTE_GPU_"))
        }
        env.update(
            PYTHONPATH=".",
            PALIMPSEST_EMBEDDING_ENABLED="0",
            PALIMPSEST_MEMORY_BACKEND="deterministic",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(fixture.path),
                "--namespace",
                "native-sequence",
                "--workspace",
                "pilot",
                "correction_history",
                new["id"],
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["events"][0]["field_diff"], expected)
        for args, token, status in (
            ({"id": new["id"]}, "wrong", 401),
            ({"id": new["id"], "workspace": "foreign"}, "fixture-reader", 403),
        ):
            with self.assertRaises(HTTPError) as caught:
                http(args, token)
            self.assertEqual(caught.exception.code, status)
            caught.exception.close()
        self.assertIn(
            "error",
            json.loads(
                provider.handle_tool_call(
                    "memory_correction_history",
                    {"id": new["id"], "workspace": "foreign"},
                )
            ),
        )
        self.assertIn(
            "error",
            json.loads(
                provider.handle_tool_call(
                    "memory_correction_history", {"id": new["id"], "limit": 0}
                )
            ),
        )
        wrong = fixture.provider("wrong-token", token="fixture-wrong")
        self.assertFalse(wrong._ready)
        fixture.store.forget(new["id"], principal=fixture.actor)
        forgotten = json.loads(
            provider.handle_tool_call("memory_correction_history", {"id": new["id"]})
        )
        self.assertEqual(forgotten["events"][0]["field_diff"]["fields"], {})
        self.assertEqual(
            http({"id": new["id"]})["events"][0]["field_diff"]["fields"], {}
        )
        print(
            "CORRECTION_DIFF_OBSERVATION "
            + json.dumps(
                {
                    "version": "correction-diff-transport-v1",
                    "samples": 1,
                    "mcp_loopback_ms": round(elapsed_ms, 3),
                    "returned_diff_utf8_bytes": len(
                        json.dumps(expected, ensure_ascii=False).encode()
                    ),
                    "http_mcp_cli_parity": True,
                    "model_gain_measured": False,
                },
                sort_keys=True,
            )
        )
