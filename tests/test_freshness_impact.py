"""Freshness policy review is bounded, scoped and bound to an exact proposal."""

import copy
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from contracts.operations import ContractError, IdempotencyConflict
from palimpsest.freshness import FreshnessPolicy
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified

AS_OF = "2026-12-01T00:00:00Z"
OLD = {"version": "old-v1", "rules": [{"review_after_days": 100}]}
PROPOSED = {
    "version": "proposed-v1",
    "rules": [
        {"review_after_days": 10, "suppress_after_days": 20},
    ],
}


class FreshnessImpactTests(unittest.TestCase):
    def setUp(self):
        runtime = {
            k: os.environ[k]
            for k in ("PATH", "LD_LIBRARY_PATH", "SYSTEMROOT")
            if k in os.environ
        }
        env = patch.dict(os.environ, runtime, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "fixture.sqlite3"
        self.store = Store(
            self.path, namespace="fixture", workspace="fixture", freshness_policy=OLD
        )
        self.service = Service(self.store, require_principal=True)
        self.principals = {}
        for role in ("agent", "read-write", "admin"):
            self.service.security.provision(
                role, "fixture", "fixture", role, token="synthetic-" + role
            )
            self.principals[role] = self.service.security.authenticate(
                "synthetic-" + role
            )
        self.rows = [
            self.fact(created)
            for created in (
                "2026-11-26T00:00:00Z",
                "2026-11-16T00:00:00Z",
                "2026-11-06T00:00:00Z",
                "unknown-clock",
            )
        ]

    def fact(self, created, **kwargs):
        row = remember_verified(
            self.store,
            "SYNTHETIC_PRIVATE_CONTENT " + created,
            "fixture:PROTECTED_SOURCE_LOCATOR",
            t_valid="2000-01-01T00:00:00Z",
            **kwargs,
        )
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET created_at=? WHERE id=?", (created, row["id"])
            )
        return row

    def snapshot(self):
        with self.store._connection() as db:
            return tuple(db.iterdump())

    def preview(self, **kwargs):
        return self.service.dispatch(
            "freshness_policy_preview",
            {
                "proposed_policy": PROPOSED,
                "as_of": AS_OF,
                **kwargs,
            },
            principal=self.principals["admin"],
        )

    def apply(self, report, policy=None, principal=None):
        return self.service.dispatch(
            "freshness_policy_apply",
            {
                "proposed_policy": PROPOSED if policy is None else policy,
                "review_token": report["review_token"],
            },
            principal=principal or self.principals["admin"],
        )

    def test_fixed_instant_counts_unknown_timestamps_and_no_database_or_provider_writes(
        self,
    ):
        before = self.snapshot()
        original = self.store.freshness_policy
        with patch.object(
            self.service.research,
            "embed_current_memories",
            side_effect=AssertionError("provider touched"),
        ):
            report = self.preview()
        self.assertEqual(report["as_of"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(report["scoped_scanned"], 4)
        self.assertEqual(report["survivors"], 4)
        self.assertEqual(report["unknown_timestamps"], 1)
        self.assertEqual(report["new_review_required"], 2)
        self.assertEqual(report["new_suppression"], 1)
        self.assertEqual(
            report["proposed_counts"],
            {
                "current": 1,
                "review": 1,
                "suppressed": 1,
                "unknown": 1,
                "unconfigured": 0,
            },
        )
        self.assertTrue(report["complete"])
        self.assertIsNotNone(report["review_token"])
        self.assertEqual(before, self.snapshot())
        self.assertIs(original, self.store.freshness_policy)
        raw = json.dumps(report)
        for secret in (
            "SYNTHETIC_PRIVATE_CONTENT",
            "PROTECTED_SOURCE_LOCATOR",
            *[r["id"] for r in self.rows],
        ):
            self.assertNotIn(secret, raw)
        self.assertEqual(report, self.preview())

    def test_foreign_private_and_ineligible_records_do_not_enter_counts(self):
        self.fact(
            "2026-11-01T00:00:00Z",
            visibility="private",
            owner_agent="other",
            owner_deployment="other",
        )
        expired = self.fact("2026-11-01T00:00:00Z")
        stale = self.fact("2026-11-01T00:00:00Z")
        conflict = self.fact("2026-11-01T00:00:00Z")
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET t_invalid='2026-11-30T00:00:00Z' WHERE id=?",
                (expired["id"],),
            )
            db.execute(
                "UPDATE memories SET stale_status='unverifiable' WHERE id=?",
                (stale["id"],),
            )
            db.execute(
                "UPDATE memories SET conflict_status='unresolved' WHERE id=?",
                (conflict["id"],),
            )
        other = Store(self.path, namespace="other", workspace="other")
        remember_verified(other, "FOREIGN_PRIVATE_TEXT", "foreign")
        report = self.preview()
        self.assertEqual(report["survivors"], 4)
        self.assertEqual(report["new_suppression"], 1)
        self.assertNotIn("FOREIGN_PRIVATE_TEXT", json.dumps(report))

    def test_partial_sample_has_no_activation_receipt(self):
        report = self.preview(scan_limit=2)
        self.assertEqual(report["scoped_scanned"], 2)
        self.assertFalse(report["complete"])
        self.assertTrue(report["truncated"])
        self.assertIsNone(report["review_token"])
        before = self.snapshot()
        with self.assertRaises(ContractError):
            self.apply(report)
        self.assertEqual(before, self.snapshot())

    def test_apply_changes_live_assessment_and_only_appends_its_audit(self):
        report = self.preview()
        with self.store._connection() as db:
            before = [
                tuple(row) for row in db.execute("SELECT * FROM memories ORDER BY id")
            ]
        result = self.apply(report)
        self.assertEqual(result["outcome"], "applied")
        self.assertEqual(result["proposed_sha256"], report["proposed_sha256"])
        self.assertNotEqual(
            result["policy_revision"], report["current_policy_revision"]
        )
        self.assertEqual(
            self.store.freshness_policy.assess(
                {"created_at": "2026-11-06T00:00:00Z"}, as_of=AS_OF
            )["freshness_status"],
            "suppressed",
        )
        with self.store._connection() as db:
            self.assertEqual(
                before,
                [
                    tuple(row)
                    for row in db.execute("SELECT * FROM memories ORDER BY id")
                ],
            )
        self.assertEqual(
            len(self.store.audit_list(operation="freshness_policy_apply")), 1
        )
        with self.assertRaises(IdempotencyConflict):
            self.apply(report)
        self.assertEqual(
            len(self.store.audit_list(operation="freshness_policy_apply")), 1
        )

    def test_changed_proposal_current_policy_or_corpus_refuses_review(self):
        report = self.preview()
        before = self.snapshot()
        changed = copy.deepcopy(PROPOSED)
        changed["rules"][0]["review_after_days"] = 11
        with self.assertRaises(IdempotencyConflict):
            self.apply(report, policy=changed)
        self.assertEqual(before, self.snapshot())
        original = self.store.freshness_policy
        self.store.freshness_policy = FreshnessPolicy(
            {"version": "external-v2", "rules": []}
        )
        with self.assertRaises(IdempotencyConflict):
            self.apply(report)
        self.store.freshness_policy = original
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET created_at='2026-11-01T00:00:00Z' WHERE id=?",
                (self.rows[0]["id"],),
            )
        before = self.snapshot()
        with self.assertRaises(IdempotencyConflict):
            self.apply(report)
        self.assertEqual(before, self.snapshot())

    def test_denied_roles_and_foreign_scope_have_no_side_effects(self):
        report = self.preview()
        before = self.snapshot()
        for principal in (
            None,
            self.principals["agent"],
            self.principals["read-write"],
            replace(self.principals["admin"], workspace="foreign"),
        ):
            for op, args in (
                ("freshness_policy_preview", {"proposed_policy": PROPOSED}),
                (
                    "freshness_policy_apply",
                    {
                        "proposed_policy": PROPOSED,
                        "review_token": report["review_token"],
                    },
                ),
            ):
                with (
                    self.subTest(op=op, principal=principal),
                    self.assertRaises(PermissionError),
                ):
                    self.service.dispatch(op, args, principal=principal)
        self.assertEqual(before, self.snapshot())

    def test_tampered_foreign_actor_and_restart_receipts_are_refused(self):
        report = self.preview()
        before = self.snapshot()
        broken = dict(report, review_token=report["review_token"] + "0")
        with self.assertRaises(ContractError):
            self.apply(broken)
        other = replace(self.principals["admin"], principal_id="other-admin")
        with self.assertRaises(IdempotencyConflict):
            self.apply(report, principal=other)
        from palimpsest.admin_settings import EngineSettings

        self.service.engine_settings = EngineSettings(self.service)
        with self.assertRaises(ContractError):
            self.apply(report)
        self.assertEqual(before, self.snapshot())

    def test_audit_failure_and_nested_or_read_only_apply_preserve_policy(self):
        report = self.preview()
        before = self.snapshot()
        original = self.store.freshness_policy
        actual = self.store.audit_event

        def fail(*args, **kwargs):
            actual(*args, **kwargs)
            raise RuntimeError("synthetic audit failure")

        with (
            patch.object(self.store, "audit_event", side_effect=fail),
            self.assertRaises(RuntimeError),
        ):
            self.apply(report)
        self.assertEqual(before, self.snapshot())
        self.assertIs(original, self.store.freshness_policy)
        with self.store.transaction(), self.assertRaises(ContractError):
            self.apply(report)
        with patch.object(self.store, "read_only", True):
            self.assertTrue(self.preview()["complete"])
            with self.assertRaises(PermissionError):
                self.apply(report)
        self.assertEqual(before, self.snapshot())
        self.assertIs(original, self.store.freshness_policy)

    def test_concurrent_review_apply_has_one_winner(self):
        report = self.preview()
        barrier = threading.Barrier(2)

        def attempt():
            barrier.wait(timeout=5)
            try:
                self.apply(report)
                return "applied"
            except IdempotencyConflict:
                return "stale"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(attempt) for _ in range(2)]
            self.assertCountEqual(
                [result.result(timeout=20) for result in results], ["applied", "stale"]
            )
        self.assertEqual(
            len(self.store.audit_list(operation="freshness_policy_apply")), 1
        )

    def test_invalid_bounds_and_sql_budget_refuse_without_counts_or_writes(self):
        before = self.snapshot()
        for arguments in (
            {"scan_limit": True},
            {"scan_limit": 0},
            {"scan_limit": 1001},
            {"as_of": "invalid"},
            {
                "proposed_policy": {
                    "version": "invalid",
                    "rules": [{"review_after_days": float("inf")}],
                }
            },
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ContractError):
                self.preview(**arguments)
        from palimpsest import freshness_impact

        with (
            patch.object(freshness_impact, "MAX_SQL_STEPS", 1),
            self.assertRaises(ContractError),
        ):
            self.preview()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.preview()["survivors"], 4)

    def test_real_http_admin_preview_apply_and_read_only_credential_refusal(self):
        from contextlib import closing
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        from adapters.global_http import APIHandler
        from adapters.http_admission import BoundedHTTPServer

        handler = type(
            "FreshnessAPI",
            (APIHandler,),
            {
                "service": self.service,
                "security": self.service.security,
            },
        )
        server = BoundedHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def post(operation, args, token="synthetic-admin"):
                request = Request(
                    f"http://127.0.0.1:{server.server_port}/v1/dispatch",
                    data=json.dumps({"operation": operation, "args": args}).encode(),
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
            args = {"proposed_policy": PROPOSED, "as_of": AS_OF}
            self.assertEqual(
                post("freshness_policy_preview", args, "synthetic-agent")[0], 403
            )
            status, report = post("freshness_policy_preview", args)
            self.assertEqual(status, 200)
            self.assertEqual(report["new_suppression"], 1)
            self.assertEqual(before, self.snapshot())
            apply = {
                "proposed_policy": PROPOSED,
                "review_token": report["review_token"],
            }
            self.assertEqual(
                post("freshness_policy_apply", apply, "synthetic-read-write")[0], 403
            )
            self.assertEqual(post("freshness_policy_apply", apply)[0], 200)
            self.assertEqual(post("freshness_policy_apply", apply)[0], 409)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_oversized_policy_and_non_ascii_token_fail_closed(self):
        report = self.preview()
        before = self.snapshot()
        invalid = [
            None,
            {},
            {"version": "x", "rules": [{}] * 101},
            {
                "version": "x",
                "rules": [{"category": "x" * 129, "review_after_days": 1}],
            },
            {"version": "x", "rules": [], "unrecognized": "hidden"},
        ]
        for policy in invalid:
            with self.subTest(policy=policy), self.assertRaises(ContractError):
                self.preview(proposed_policy=policy)
        with self.assertRaises(ContractError):
            self.apply(dict(report, review_token="invalid.☃"))
        self.assertEqual(before, self.snapshot())

    def test_audit_callback_population_change_rolls_back_before_policy_publication(
        self,
    ):
        report = self.preview()
        before = self.snapshot()
        original = self.store.freshness_policy
        audit = self.store.audit_event

        def change(*args, **kwargs):
            audit(*args, **kwargs)
            with self.store._connection(write=True) as db:
                db.execute(
                    "UPDATE memories SET created_at='2026-11-01T00:00:00Z' WHERE id=?",
                    (self.rows[0]["id"],),
                )

        with (
            patch.object(self.store, "audit_event", side_effect=change),
            self.assertRaises(IdempotencyConflict),
        ):
            self.apply(report)
        self.assertEqual(before, self.snapshot())
        self.assertIs(original, self.store.freshness_policy)

    def test_default_limit_reports_a_large_scope_as_a_partial_sample(self):
        with self.store.transaction() as db:
            for index in range(501):
                row = remember_verified(
                    self.store,
                    f"Synthetic bulk policy fixture {index}",
                    "fixture:bulk",
                    t_valid="2000-01-01T00:00:00Z",
                )
                db.execute(
                    "UPDATE memories SET created_at='2026-11-01T00:00:00Z' WHERE id=?",
                    (row["id"],),
                )
        before = self.snapshot()
        report = self.preview()
        self.assertEqual(report["scan_limit"], 500)
        self.assertEqual(report["scoped_scanned"], 500)
        self.assertEqual(report["survivors"], 500)
        self.assertTrue(report["counts_are_sample_only"])
        self.assertFalse(report["complete"])
        self.assertIsNone(report["review_token"])
        self.assertEqual(before, self.snapshot())

    def test_source_selector_is_literal_with_embedded_nul_and_multibyte_text(self):
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET source=? WHERE id=?",
                ("fixture\x00changed:locator", self.rows[2]["id"]),
            )
        policy = {
            "version": "literal-v1",
            "rules": [{"source_type": "fixture", "suppress_after_days": 20}],
        }
        self.assertEqual(self.preview(proposed_policy=policy)["new_suppression"], 0)
        multibyte = "é" * 128
        with self.store._connection(write=True) as db:
            db.execute(
                "UPDATE memories SET source=? WHERE id=?",
                (multibyte + ":locator", self.rows[2]["id"]),
            )
        policy["rules"][0]["source_type"] = multibyte
        self.assertEqual(self.preview(proposed_policy=policy)["new_suppression"], 1)

    def test_policy_is_not_visible_before_audit_transaction_commits(self):
        from contextlib import contextmanager

        report = self.preview()
        before = self.snapshot()
        original = self.store.freshness_policy
        transaction = self.store.transaction

        @contextmanager
        def failed_commit():
            with transaction() as db:
                yield db
                self.assertIs(self.store.freshness_policy, original)
                raise RuntimeError("synthetic commit refusal")

        with (
            patch.object(self.store, "transaction", side_effect=failed_commit),
            self.assertRaisesRegex(RuntimeError, "synthetic commit refusal"),
        ):
            self.apply(report)
        self.assertEqual(before, self.snapshot())
        self.assertIs(original, self.store.freshness_policy)
