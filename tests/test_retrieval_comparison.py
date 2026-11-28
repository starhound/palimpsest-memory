"""Controlled retrieval comparisons never create evidence or infer correctness."""

import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from contracts.operations import ContractError
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

AS_OF = "2026-12-01T00:00:00Z"
LEFT = {"version": "lexical-v1"}
RIGHT = {"version": "result-diversity-v2"}


@unittest.skipUnless(
    hasattr(sqlite3.Connection, "setlimit"),
    "bounded comparison needs Python 3.11+ SQLite limits",
)
class RetrievalComparisonTests(unittest.TestCase):
    def setUp(self):
        runtime = {
            k: os.environ[k]
            for k in ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT")
            if k in os.environ
        }
        environment = patch.dict(os.environ, runtime, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "fixture.sqlite3"
        self.store = Store(self.path, namespace="fixture", workspace="fixture")
        self.service = Service(self.store, require_principal=True)
        self.principals = {}
        for role in ("agent", "read-write", "admin"):
            self.service.security.provision(
                role, "fixture", "fixture", role, token="synthetic-" + role
            )
            self.principals[role] = self.service.security.authenticate(
                "synthetic-" + role
            )
        self.counter = 0
        for index in range(6):
            self.fact(
                "Cedar backup uses SQLite reliable durable local storage replica"
                + "." * (index + 1)
            )
        self.independent = self.fact(
            "Cedar backup uses SQLite reliable durable local storage replica",
            "source:b",
        )
        self.distinct = self.fact(
            "Cedar backup recovery requires offline checksum validation"
        )

    def fact(self, text, source="source:a", **kwargs):
        self.counter += 1
        with patch(
            "palimpsest.store.uuid.uuid4", return_value=uuid.UUID(int=self.counter)
        ):
            return remember_verified(
                self.store, text, source, t_valid="2000-01-01T00:00:00Z", **kwargs
            )

    def snapshot(self):
        with self.store._connection() as db:
            return tuple(db.iterdump())

    def compare(self, **kwargs):
        return self.service.dispatch(
            "retrieval_policy_compare",
            {
                "query": "Cedar backup",
                "left_policy": LEFT,
                "right_policy": RIGHT,
                "limit": 3,
                "as_of": AS_OF,
                **kwargs,
            },
            principal=self.principals["admin"],
        )

    def test_real_rank_deltas_match_existing_policy_implementations_without_text_or_writes(
        self,
    ):
        before = self.snapshot()
        policy = self.store.freshness_policy
        with patch.object(
            self.service.research,
            "configured_hybrid_search",
            side_effect=AssertionError("provider path touched"),
        ):
            report = self.compare()
        self.assertTrue(report["complete"])
        left = [row["id"] for row in report["arms"]["left"]["results"]]
        right = [row["id"] for row in report["arms"]["right"]["results"]]
        self.assertNotEqual(left, right)
        kwargs = {
            "query": "Cedar backup",
            "limit": 3,
            "as_of": AS_OF,
            "resolve": False,
            "principal": self.principals["admin"],
        }
        self.assertEqual(left, [row["id"] for row in self.store.search(**kwargs)])
        self.assertEqual(
            right,
            [
                row["id"]
                for row in self.store.search(
                    **kwargs, diversity_policy={"version": "result-diversity-v2"}
                )
            ],
        )
        self.assertTrue(report["deltas"])
        for row in report["deltas"]:
            self.assertIn(row["id"], set(left) | set(right))
            if row["left_rank"] is not None and row["right_rank"] is not None:
                self.assertEqual(
                    row["rank_delta"], row["left_rank"] - row["right_rank"]
                )
        self.assertEqual(before, self.snapshot())
        self.assertIs(policy, self.store.freshness_policy)
        raw = json.dumps(report)
        for text in (
            "Cedar backup",
            "source:a",
            "source:b",
            "offline checksum validation",
        ):
            self.assertNotIn(text, raw)
        self.assertEqual(report["quality_judgment"], "not_evaluated")
        import hashlib

        self.assertEqual(
            report["query_sha256"], hashlib.sha256(b"Cedar backup").hexdigest()
        )
        self.assertEqual(report, self.compare())

    def test_private_foreign_stale_and_secret_records_cannot_enter_deltas(self):
        hidden = self.fact(
            "Cedar backup HIDDEN_PRIVATE_TEXT",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        stale = self.fact("Cedar backup HIDDEN_STALE_TEXT")
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET stale_status='unverifiable' WHERE id=?",
                (stale["id"],),
            )
        foreign = Store(self.path, namespace="other", workspace="other")
        other = remember_verified(foreign, "Cedar backup FOREIGN_TEXT", "foreign")
        secret = self.store.remember(
            "Cedar backup SECRET_TEXT", "fixture", category="secret"
        )
        report = self.compare(limit=8)
        self.assertTrue(report["complete"])
        raw = json.dumps(report)
        for text in (
            hidden["id"],
            stale["id"],
            other["id"],
            secret["id"],
            "HIDDEN",
            "FOREIGN",
            "SECRET_TEXT",
        ):
            self.assertNotIn(text, raw)

    def test_roles_scope_and_missing_principal_are_refused_without_writes(self):
        before = self.snapshot()
        args = {"query": "Cedar backup", "left_policy": LEFT, "right_policy": RIGHT}
        for principal in (
            None,
            self.principals["agent"],
            self.principals["read-write"],
            replace(self.principals["admin"], workspace="foreign"),
        ):
            with self.subTest(principal=principal), self.assertRaises(PermissionError):
                self.service.dispatch(
                    "retrieval_policy_compare", args, principal=principal
                )
        self.assertEqual(before, self.snapshot())

    def test_identical_arms_and_unrelated_queries_do_not_invent_differences(self):
        report = self.compare(right_policy=LEFT)
        self.assertTrue(report["complete"])
        self.assertTrue(all(row["rank_delta"] == 0 for row in report["deltas"]))
        empty = self.compare(query="xylophonic-neutrino-absent")
        self.assertTrue(empty["complete"])
        self.assertEqual(empty["deltas"], [])
        self.assertEqual(empty["arms"]["left"]["results"], [])

    def test_candidate_and_shared_work_limits_clear_both_arms(self):
        for settings, reason in (
            ({"candidate_limit": 3}, "candidate_limit"),
            ({"work_limit": 1}, "work_limit"),
            ({"sql_step_limit": 100}, "sql_step_limit"),
        ):
            with self.subTest(settings=settings):
                report = self.compare(**settings)
                self.assertFalse(report["complete"])
                self.assertIn(reason, report["truncation_reasons"])
                self.assertEqual(report["deltas"], [])
                self.assertEqual(report["arms"]["left"]["results"], [])
                self.assertEqual(report["arms"]["right"]["results"], [])
        self.assertTrue(self.compare()["complete"])

    def test_write_attempt_is_blocked_and_no_partial_deltas_escape(self):
        before = self.snapshot()

        def write(*args, **kwargs):
            with self.store._connection() as db:
                db.execute("UPDATE memories SET status='deleted'")
            return []

        with patch.object(self.store, "_search", side_effect=write):
            report = self.compare()
        self.assertFalse(report["complete"])
        self.assertIn("write_refused", report["truncation_reasons"])
        self.assertEqual(report["deltas"], [])
        self.assertEqual(before, self.snapshot())

    def test_same_snapshot_and_instant_survive_a_concurrent_correction(self):
        # WAL permits the independent writer to commit while the comparison's
        # read snapshot is pinned; neither arm may mix the new revision in.
        from contextlib import closing

        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        writer = Store(self.path, namespace="fixture", workspace="fixture")
        from palimpsest import result_diversity

        select = result_diversity.select
        removed = self.independent["id"]

        def change(rows, limit, policy, **kwargs):
            writer.forget(removed)
            return select(rows, limit, policy, **kwargs)

        with patch.object(result_diversity, "select", side_effect=change):
            report = self.compare(limit=8)
        self.assertTrue(report["complete"])
        self.assertEqual(report["as_of"], "2026-12-01T00:00:00+00:00")
        self.assertIn(removed, {row["id"] for row in report["arms"]["left"]["results"]})
        self.assertIn(
            removed, {row["id"] for row in report["arms"]["right"]["results"]}
        )
        next_report = self.compare(limit=8)
        self.assertNotEqual(report["corpus_revision"], next_report["corpus_revision"])
        self.assertNotIn(removed, json.dumps(next_report))

    def test_invalid_policy_or_bounds_and_nested_transaction_refuse(self):
        invalid = (
            {"left_policy": {}},
            {"right_policy": {"version": "invented"}},
            {"left_policy": {"version": "lexical-v1", "relevance_floor": 0.5}},
            {
                "right_policy": {
                    "version": "result-diversity-v2",
                    "relevance_floor": float("nan"),
                }
            },
            {"candidate_limit": 257},
            {"limit": True},
            {"limit": 21},
            {"work_limit": 0},
            {"sql_step_limit": 200001},
            {"prefetch": "false"},
            {"as_of": "invalid"},
            {"query": "x" * 2049},
            {"query": chr(0xD800)},
        )
        before = self.snapshot()
        for args in invalid:
            with self.subTest(args=args), self.assertRaises(ContractError):
                self.compare(**args)
        with self.store.transaction(), self.assertRaises(ContractError):
            self.compare()
        self.assertEqual(before, self.snapshot())

    def test_read_only_store_and_oversized_row_or_output_limits(self):
        from palimpsest import retrieval_comparison

        with patch.object(self.store, "read_only", True):
            self.assertTrue(self.compare()["complete"])
        with patch.object(retrieval_comparison, "MAX_OUTPUT_BYTES", 1800):
            report = self.compare(limit=8)
            self.assertFalse(report["complete"])
            self.assertEqual(report["deltas"], [])
            self.assertIn("output_limit", report["truncation_reasons"])
        self.fact("Cedar backup " + "oversized " * 3000)
        report = self.compare(limit=8)
        self.assertFalse(report["complete"])
        self.assertIn("row_size_limit", report["truncation_reasons"])
        self.assertEqual(report["deltas"], [])

    def test_second_arm_spends_the_remaining_shared_work_budget(self):
        from palimpsest import retrieval_comparison

        arm = retrieval_comparison._arm
        consumed = []

        def observe(*args):
            result = arm(*args)
            consumed.append(args[-1].work)
            return result

        with patch.object(retrieval_comparison, "_arm", side_effect=observe):
            self.assertTrue(self.compare(left_policy=RIGHT)["complete"])
        report = self.compare(left_policy=RIGHT, work_limit=consumed[0] + 1)
        self.assertFalse(report["complete"])
        self.assertIn("work_limit", report["truncation_reasons"])
        self.assertEqual(report["deltas"], [])
        self.assertEqual(report["arms"]["left"]["results"], [])

    def test_missing_sqlite_limit_support_refuses_without_unbounded_fallback(self):
        from palimpsest import retrieval_comparison

        before = self.snapshot()
        with patch.object(
            retrieval_comparison, "_limits_available", return_value=False
        ):
            with self.assertRaisesRegex(ContractError, "SQLite limit support"):
                self.compare()
        self.assertEqual(before, self.snapshot())

    def test_authenticated_http_compares_and_refuses_read_only_credentials(self):
        import threading
        from contextlib import closing
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import APIHandler
        from adapters.http_admission import BoundedHTTPServer

        handler = type(
            "ComparisonAPI",
            (APIHandler,),
            {"service": self.service, "security": self.service.security},
        )
        server = BoundedHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def post(token, **args):
                request = Request(
                    f"http://127.0.0.1:{server.server_port}/v1/dispatch",
                    data=json.dumps(
                        {
                            "operation": "retrieval_policy_compare",
                            "args": {
                                "query": "Cedar backup",
                                "left_policy": LEFT,
                                "right_policy": RIGHT,
                                "as_of": AS_OF,
                                **args,
                            },
                        }
                    ).encode(),
                    headers={
                        "Authorization": "Bearer " + token,
                        "Content-Type": "application/json",
                    },
                )
                try:
                    response = urlopen(request, timeout=10)
                except HTTPError as exc:
                    response = exc
                with closing(response):
                    payload = json.load(response)
                    return response.code, payload.get("result", payload)

            before = self.snapshot()
            self.assertEqual(post("synthetic-agent")[0], 403)
            status, result = post("synthetic-admin")
            self.assertEqual(status, 200)
            self.assertTrue(result["complete"])
            self.assertEqual(post("synthetic-admin", namespace="other")[0], 403)
            self.assertEqual(before, self.snapshot())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
            self.assertFalse(thread.is_alive())
