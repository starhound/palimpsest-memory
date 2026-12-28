import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.security import CredentialRegistry

from palimpsest import cognition as c
from palimpsest import cognition_lifecycle as lc
from palimpsest.store import Store
from tests.test_opensearch_aggregate import Fixture


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class LifecycleBase:
    """Shared behaviour, run once per working-set store backend."""

    def make_store(self, state):
        raise NotImplementedError

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store.db", "demo", "desk")
        self.ids = [self.store.remember(f"Paper label release version {i}.", "user")["id"] for i in (1, 2, 3)]
        for ident in self.ids:
            self.store.provenance_repair(ident, source_ref="tests/test_cognition_engine_lifecycle.py")
        self.token = CredentialRegistry(self.store).provision("one", "test", "desk")["token"]
        self.clock = Clock()
        self.backend_state = {}
        self.engine = self.open()

    def open(self, policy=None, token=None, context_ttl_s=None):
        state = lc.State(lc.open_private_db(self.root / "state"))
        self.addCleanup(state.close)
        source = c.Native(self.store, token or self.token)
        return lc.Engine(source, self.make_store(state), state, policy=policy, clock=self.clock,
                         context_ttl_s=context_ttl_s)

    def bind(self, engine=None, ids=None, name="set-a", request="r1"):
        return (engine or self.engine).bind(name, ids or self.ids[:2], confirm=True, request_id=request)

    # -- explicit binding ---------------------------------------------------------------
    def test_binding_needs_confirmation_and_never_stores_content(self):
        with self.assertRaises(PermissionError):
            self.engine.bind("set-a", self.ids[:2], confirm=False, request_id="r1")
        self.assertEqual(self.engine.status("set-a"), {"status": "not_found"})
        bound = self.bind()
        self.assertEqual((bound["status"], bound["generation"], [r["id"] for r in bound["refs"]]),
                         ("bound", 1, self.ids[:2]))
        raw = json.dumps(self.engine.store.get("set-a"))
        self.assertNotIn("Paper label", raw)
        with self.assertRaises(ValueError):
            self.engine.bind("set-a", self.ids[:1] * 2, confirm=True, request_id="r2")
        with self.assertRaises(ValueError):
            self.engine.bind("bad name!", self.ids[:1], confirm=True, request_id="r2")

    def test_bind_is_idempotent_and_never_overwrites(self):
        first = self.bind()
        self.assertEqual(self.bind(), first)
        with self.assertRaises(lc.WorkingSetConflict):
            self.engine.bind("set-a", self.ids[:1], confirm=True, request_id="other")
        self.assertEqual(self.engine.status("set-a")["refs"], first["refs"])

    def test_confirmed_refresh_is_conditional_auditable_and_idempotent(self):
        original = self.bind()
        refreshed = self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                        confirm=True, request_id="refresh-1")
        self.assertEqual((refreshed["status"], refreshed["generation"]), ("bound", 2))
        self.assertEqual([ref["id"] for ref in refreshed["refs"]], self.ids[1:])
        self.assertEqual(self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                             confirm=True, request_id="refresh-1"), refreshed)
        self.assertNotEqual(refreshed["refs"], original["refs"])
        self.assertEqual(self.engine.output("set-a")["status"], "ok")
        with self.assertRaises(lc.WorkingSetConflict):
            self.engine.refresh("set-a", self.ids[:1], expected_generation=1,
                                confirm=True, request_id="refresh-2")

    def test_task_context_ttl_expires_only_working_set_not_source(self):
        engine = self.open(context_ttl_s=10)
        bound = self.bind(engine, name="ttl-set")
        self.assertEqual(bound["status"], "bound")
        self.clock.now += 10
        self.assertEqual(engine.output("ttl-set"), {"status": "expired"})
        self.assertEqual(engine.status("ttl-set")["status"], "expired")
        self.assertIsNotNone(self.store.inspect(self.ids[0]))
        rebound = engine.bind("ttl-set", self.ids[:1], confirm=True, request_id="ttl-rebind")
        self.assertEqual((rebound["status"], rebound["generation"]), ("bound", 2))

    def test_withdrawal_after_second_observation_withholds_output(self):
        self.bind()
        original = self.engine._observe
        observations = []

        def withdraw(record):
            result = original(record)
            observations.append(result)
            if len(observations) == 2:
                self.engine.forget("set-a", confirm=True, request_id="withdraw")
            return result

        with patch.object(self.engine, "_observe", side_effect=withdraw):
            self.assertEqual(self.engine.output("set-a"), {"status": "unavailable"})
        self.assertEqual(self.open().status("set-a")["status"], "forgotten")

    def test_revocation_at_selection_boundary_preserves_prior_pins(self):
        registry = CredentialRegistry(self.store)
        reader = registry.provision("temporary", "test", "desk")
        admin = registry.authenticate(registry.provision("ops", "test", "desk", "admin")["token"])
        engine = self.open(token=reader["token"])
        before = self.bind(engine)
        original = engine.source.snapshot
        calls = []

        def revoke(ids, **kwargs):
            result = original(ids, **kwargs)
            if ids:
                calls.append(result)
                if len(calls) == 2:
                    registry.revoke(reader["credential_id"], actor=admin)
            return result

        with patch.object(engine.source, "snapshot", side_effect=revoke):
            result = engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                    confirm=True, request_id="revoked")
        self.assertEqual(result, {"status": "unavailable"})
        self.assertEqual(engine.store.get("set-a")["refs"], before["refs"])
        self.assertEqual(self.open(token=reader["token"]).output("set-a"), {"status": "unavailable"})

    def test_task_context_ttl_expiry_during_delivery_withholds_items(self):
        engine = self.open(context_ttl_s=10)
        engine.bind("ttl-delivery", self.ids[:1], confirm=True, request_id="ttl-delivery-bind")
        expiry = self.clock.now + 10
        original = engine._observe
        calls = 0

        def cross_expiry(record):
            nonlocal calls
            result = original(record)
            calls += 1
            if calls == 2:
                self.clock.now = expiry
            return result

        with patch.object(engine, "_observe", side_effect=cross_expiry):
            result = engine.output("ttl-delivery")
        self.assertEqual(result, {"status": "expired"})
        self.assertEqual(engine.store.get("ttl-delivery")["refs"], [])

    def test_refresh_cannot_renew_context_expiring_during_selection(self):
        engine = self.open(context_ttl_s=10)
        self.bind(engine)
        snapshot = engine.source.snapshot
        expiry = self.clock.now + 10

        def advance_clock(ids, **kwargs):
            rows = snapshot(ids, **kwargs)
            if ids:
                self.clock.now = expiry
            return rows

        with patch.object(engine.source, "snapshot", side_effect=advance_clock):
            result = engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                    confirm=True, request_id="refresh-expiring")
        self.assertEqual(result, {"status": "expired"})
        self.assertEqual(engine.store.get("set-a")["refs"], [])
        self.assertIsNotNone(self.store.inspect(self.ids[0]))

    def test_refresh_replay_rechecks_owner_before_returning_receipt(self):
        bound = self.bind()
        refreshed = self.engine.refresh("set-a", self.ids[1:], expected_generation=bound["generation"],
                                        confirm=True, request_id="refresh-owner")
        other = Store(self.root / "other.db", "demo", "desk")
        other_token = CredentialRegistry(other).provision("two", "test", "desk")["token"]
        other_engine = lc.Engine(c.Native(other, other_token), self.engine.store,
                                 self.engine.state, clock=self.clock)
        with self.assertRaises(PermissionError):
            other_engine.refresh("set-a", self.ids[1:], expected_generation=bound["generation"],
                                 confirm=True, request_id="refresh-owner")
        self.assertEqual(self.engine.store.get("set-a")["generation"], refreshed["generation"])

    def test_refresh_replay_cannot_renew_context_expiring_during_selection(self):
        engine = self.open(context_ttl_s=10)
        bound = self.bind(engine)
        refreshed = engine.refresh("set-a", self.ids[1:], expected_generation=bound["generation"],
                                   confirm=True, request_id="refresh-replay-expiry")
        expiry = self.clock.now + 10
        snapshot = engine.source.snapshot

        def advance_clock(ids, **kwargs):
            rows = snapshot(ids, **kwargs)
            if ids:
                self.clock.now = expiry
            return rows

        with patch.object(engine.source, "snapshot", side_effect=advance_clock):
            result = engine.refresh("set-a", self.ids[1:], expected_generation=bound["generation"],
                                    confirm=True, request_id="refresh-replay-expiry")
        self.assertEqual(result, {"status": "expired"})
        self.assertEqual(engine.store.get("set-a")["refs"], [])
        self.assertEqual(refreshed["generation"], 2)
        self.assertIsNotNone(self.store.inspect(self.ids[1]))

    def test_refresh_replay_repairs_schedule_after_committed_update_interruption(self):
        for failed_step in ("_purge", "register"):
            with self.subTest(failed_step=failed_step):
                set_id = f"set-{failed_step}"
                bound = self.bind(name=set_id, request=f"bind-{failed_step}")
                target = self.engine._purge if failed_step == "_purge" else self.engine.state.register
                with patch.object(target.__self__, failed_step, side_effect=RuntimeError("interrupted")):
                    with self.assertRaisesRegex(RuntimeError, "interrupted"):
                        self.engine.refresh(set_id, self.ids[1:], expected_generation=bound["generation"],
                                            confirm=True, request_id=f"refresh-{failed_step}")
                self.assertEqual(self.engine.store.get(set_id)["generation"], 2)
                restarted = self.open()
                replay = restarted.refresh(set_id, self.ids[1:], expected_generation=bound["generation"],
                                           confirm=True, request_id=f"refresh-{failed_step}")
                self.assertEqual(replay["generation"], 2)
                refs = [row[0] for row in restarted.state.db.execute(
                    "SELECT ref_id FROM cog_lc_refs WHERE set_id=? ORDER BY ref_id", (set_id,))]
                self.assertEqual(refs, sorted(self.ids[1:]))
                schedule = restarted.state.schedule(set_id)
                self.assertIsNotNone(schedule)
                self.assertEqual(schedule["owner"], self.engine.store.get(set_id)["owner"])


    def test_refresh_after_correction_requires_new_confirmed_refs(self):
        self.bind()
        self.store.correct(self.ids[0], "Paper label release version 9.", "user")
        self.assertEqual(self.engine.output("set-a")["status"], "invalidated")
        refreshed = self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                        confirm=True, request_id="refresh-correction")
        self.assertEqual((refreshed["status"], refreshed["generation"]), ("bound", 2))
        self.assertEqual([ref["id"] for ref in refreshed["refs"]], self.ids[1:])
        self.assertEqual(self.engine.output("set-a")["status"], "ok")

    def test_refresh_conflict_after_selection_preserves_concurrent_binding(self):
        original = self.bind()
        real_snapshot = self.engine.source.snapshot

        def concurrent(ids, partial=False):
            result = real_snapshot(ids, partial=partial)
            if not partial:
                current = self.engine.store.get("set-a")
                self.engine.store.update("set-a", expected_revision=current["revision"],
                                         changes={"operator_note": "pinned choice"}, request_id="operator-change")
            return result

        with patch.object(self.engine.source, "snapshot", side_effect=concurrent):
            with self.assertRaises(lc.WorkingSetConflict):
                self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                    confirm=True, request_id="refresh-race")
        current = self.engine.store.get("set-a")
        self.assertEqual(current["refs"], original["refs"])
        self.assertEqual(current["operator_note"], "pinned choice")

    def test_refresh_survives_engine_restart_and_old_generation_is_rejected(self):
        self.bind()
        refreshed = self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                        confirm=True, request_id="refresh-restart")
        replacement = self.open()
        self.assertEqual(replacement.status("set-a")["generation"], 2)
        self.assertEqual(replacement.output("set-a")["status"], "ok")
        with self.assertRaises(lc.WorkingSetConflict):
            replacement.refresh("set-a", self.ids[:1], expected_generation=1,
                                confirm=True, request_id="late-refresh")
        self.assertEqual(replacement.status("set-a")["refs"], refreshed["refs"])

    def test_refresh_requires_confirmation_and_preserves_binding_on_outage(self):
        original = self.bind()
        with self.assertRaises(PermissionError):
            self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                confirm=False, request_id="refresh-1")
        with patch.object(self.engine.source, "snapshot", side_effect=TimeoutError):
            self.assertEqual(self.engine.refresh("set-a", self.ids[1:], expected_generation=1,
                                                 confirm=True, request_id="refresh-1"),
                             {"status": "unavailable"})
        self.assertEqual(self.engine.status("set-a")["refs"], original["refs"])

    # -- exact output -------------------------------------------------------------------
    def test_output_is_exact_current_content_only(self):
        self.bind()
        out = self.engine.output("set-a")
        self.assertEqual(out["status"], "ok")
        self.assertEqual([i["id"] for i in out["items"]], self.ids[:2])
        self.assertEqual(out["items"][0]["content"], "Paper label release version 1.")

    def test_corrected_evidence_invalidates_without_refresh_or_stale_output(self):
        bound = self.bind()
        self.store.correct(self.ids[0], "Paper label release version 9.", "user")
        result = self.engine.output("set-a")
        self.assertEqual(result["status"], "invalidated")
        self.assertNotIn("items", result)
        self.assertNotIn("version 1", json.dumps(result))
        stored = self.engine.store.get("set-a")
        self.assertEqual((stored["state"], stored["refs"]), ("invalidated", []))
        self.assertEqual(result["invalid"][0]["reason"], "no_longer_eligible")
        self.assertNotIn(self.ids[0], json.dumps(stored))
        # Sticky: nothing re-pins the new revision, and no content is ever served.
        self.assertEqual(self.engine.output("set-a")["status"], "invalidated")
        with self.assertRaises(lc.WorkingSetConflict):
            self.engine.bind("set-a", self.ids[1:2], confirm=True, request_id="r2")
        self.assertEqual(self.bind(), {**bound, "status": "invalidated", "refs": [],
                                       "invalid": stored["invalid"]})  # replay reports the truth

    def test_changed_provenance_is_a_revision_change_not_a_silent_repin(self):
        self.bind()
        real = self.engine.source.snapshot

        def changed(ids, partial=False):
            scope, rows = real(ids, partial=partial)
            return scope, [dict(r, revision="x" * 64) if r["id"] == self.ids[0] else r for r in rows]

        with patch.object(self.engine.source, "snapshot", side_effect=changed):
            result = self.engine.output("set-a")
        self.assertEqual(result["status"], "invalidated")
        self.assertEqual([i["reason"] for i in result["invalid"]], ["revision_changed"])
        self.assertNotIn("items", result)

    def test_forgotten_evidence_invalidates_then_explicit_rebind_works(self):
        self.bind()
        self.store.forget(self.ids[1])
        self.assertEqual(self.engine.recheck("set-a")["status"], "invalidated")
        self.assertIsNone(self.engine.state.schedule("set-a"))
        self.assertEqual(self.engine.forget("set-a", confirm=True, request_id="f1")["status"], "forgotten")
        self.assertEqual(self.engine.output("set-a"), {"status": "forgotten"})
        again = self.engine.bind("set-a", [self.ids[0], self.ids[2]], confirm=True, request_id="r3")
        self.assertEqual((again["status"], again["generation"]), ("bound", 2))
        self.assertEqual(self.engine.output("set-a")["status"], "ok")

    def test_request_ids_cannot_resurrect_or_lose_a_schedule(self):
        first = self.bind()
        self.engine.state.unregister("set-a")  # a crash after the record committed, before the schedule
        self.assertEqual(self.bind(), first)
        self.assertIsNotNone(self.engine.state.schedule("set-a"))
        self.engine.forget("set-a", confirm=True, request_id="f1")
        with self.assertRaises(lc.WorkingSetConflict):
            self.bind()
        self.assertIsNone(self.engine.state.schedule("set-a"))

    def test_outage_and_read_skew_are_not_revocation(self):
        self.bind()
        with patch.object(self.engine.source, "snapshot", side_effect=TimeoutError):
            self.assertEqual(self.engine.recheck("set-a"), {"status": "unavailable"})
        self.assertEqual(self.engine.store.get("set-a")["state"], "active")
        real = self.engine.source.snapshot
        calls = []

        def skewed(ids, partial=False):
            scope, rows = real(ids, partial=partial)
            calls.append(1)
            if partial and len(calls) % 2 == 0:
                rows = rows[:1]
            return scope, rows

        with patch.object(self.engine.source, "snapshot", side_effect=skewed):
            self.assertEqual(self.engine.recheck("set-a"), {"status": "unavailable"})
        self.assertEqual(self.engine.store.get("set-a")["state"], "active")
        self.assertEqual(self.engine.recheck("set-a")["status"], "ok")

    def test_different_credential_scope_cannot_touch_the_set(self):
        self.bind()
        other = Store(self.root / "other.db", "demo", "desk")
        other_token = CredentialRegistry(other).provision("two", "test", "desk")["token"]
        engine = lc.Engine(c.Native(other, other_token), self.engine.store, self.engine.state, clock=self.clock)
        self.assertEqual(engine.recheck("set-a"), {"status": "scope_mismatch"})
        self.assertEqual(engine.output("set-a"), {"status": "scope_mismatch"})
        self.assertEqual(self.engine.store.get("set-a")["state"], "active")
        with self.assertRaises(PermissionError):
            engine.forget("set-a", confirm=False, request_id="x")
        # The other scope cannot even resolve these ids, so it can neither bind nor adopt them.
        self.assertEqual(engine.bind("set-a", self.ids[:1], confirm=True, request_id="x"),
                         {"status": "unavailable"})
        self.assertEqual(self.engine.store.get("set-a")["state"], "active")

    # -- restart -------------------------------------------------------------------------
    def test_restart_keeps_sets_schedule_and_idempotence(self):
        first = self.bind()
        self.engine.state.close()
        reopened = self.open()
        self.assertEqual(reopened.status("set-a")["refs"], first["refs"])
        self.assertIsNotNone(reopened.state.schedule("set-a"))
        self.assertEqual(self.bind(reopened), first)
        self.assertEqual(reopened.output("set-a")["status"], "ok")
        self.store.forget(self.ids[0])
        reopened.state.close()
        again = self.open()
        self.assertEqual(again.recheck("set-a")["status"], "invalidated")
        self.assertEqual(again.recheck("set-a")["status"], "invalidated")

    # -- maintenance policy --------------------------------------------------------------
    def test_nothing_runs_without_explicit_policy(self):
        self.bind()
        self.store.forget(self.ids[0])
        self.clock.now += 10_000
        self.assertEqual(self.engine.tick(), {"status": "disabled"})
        self.assertEqual(self.engine.store.get("set-a")["state"], "active")
        expired = lc.MaintenancePolicy("operator-one", recheck=True, expires_at=self.clock.now - 1)
        engine = self.open(expired)
        self.assertEqual(engine.tick(), {"status": "disabled"})
        self.assertEqual(engine.store.get("set-a")["state"], "active")
        paused = self.open(lc.MaintenancePolicy("operator-one"))
        self.assertEqual(paused.tick()["recheck"], [])
        self.assertEqual(paused.store.get("set-a")["state"], "active")

    def test_tick_is_incremental_bounded_and_isolates_failures(self):
        policy = lc.MaintenancePolicy("operator-one", recheck=True, max_items=2, interval_s=60)
        engine = self.open(policy)
        for n, ident in enumerate(self.ids):
            self.bind(engine, [ident], name=f"set-{n}", request=f"r{n}")
        self.assertEqual(engine.tick()["recheck"], [])  # nothing is due yet
        self.clock.now += 61
        original = engine.store.get

        def flaky(set_id):
            if set_id == "set-0":
                raise RuntimeError("private detail must not escape")
            return original(set_id)

        with patch.object(engine.store, "get", side_effect=flaky):
            first = engine.tick()
        self.assertEqual([r["set_id"] for r in first["recheck"]], ["set-0", "set-1"])
        self.assertEqual(first["recheck"][0]["status"], "error:RuntimeError")
        self.assertNotIn("private", json.dumps(first))
        self.assertEqual(first["recheck"][1]["status"], "ok")
        second = engine.tick()
        self.assertEqual([r["set_id"] for r in second["recheck"]], ["set-2"])
        self.assertEqual(engine.state.schedule("set-0")["failures"], 1)
        self.assertGreater(engine.state.schedule("set-0")["next_due"], self.clock.now + 60)  # backed off
        self.assertEqual(engine.tick()["recheck"], [])

    def test_hook_marks_only_sets_pinning_the_changed_evidence(self):
        policy = lc.MaintenancePolicy("operator-one", recheck=True, interval_s=3600)
        engine = self.open(policy)
        self.bind(engine, [self.ids[0]], name="set-0", request="r0")
        self.bind(engine, [self.ids[2]], name="set-2", request="r2")
        self.store.forget(self.ids[0])
        self.assertEqual(engine.tick()["recheck"], [])
        self.assertEqual(lc.Hooks(engine).evidence_revoked([self.ids[0], "unrelated"]), ["set-0"])
        report = engine.tick()["recheck"]
        self.assertEqual(report, [{"set_id": "set-0", "status": "invalidated"}])
        self.assertEqual(engine.store.get("set-2")["state"], "active")

    def test_sets_of_another_scope_are_not_processed(self):
        policy = lc.MaintenancePolicy("operator-one", recheck=True, interval_s=60)
        engine = self.open(policy)
        self.bind(engine, [self.ids[0]], name="set-0", request="r0")
        other = Store(self.root / "other.db", "demo", "desk")
        other_token = CredentialRegistry(other).provision("two", "test", "desk")["token"]
        foreign = lc.Engine(c.Native(other, other_token), engine.store, engine.state, policy=policy,
                            clock=self.clock)
        self.clock.now += 61
        self.assertEqual(foreign.tick()["recheck"], [])
        self.assertEqual(engine.state.schedule("set-0")["failures"], 0)

    def test_policy_validation_is_strict(self):
        for bad in ({}, {"authorized_by": "x", "surprise": True},
                    {"authorized_by": "x", "recheck": "yes"},
                    {"authorized_by": "x", "approve_unique": True},
                    {"authorized_by": "x", "adjudicate": True, "approve_unique": True},
                    {"authorized_by": "x", "max_items": 0}, {"authorized_by": "x", "interval_s": True}):
            with self.assertRaises(ValueError, msg=bad):
                lc.MaintenancePolicy.from_mapping(bad)
        ok = lc.MaintenancePolicy.from_mapping({"authorized_by": "x", "adjudicate": True,
                                                "approve_unique": True, "personal_owner": "o"})
        self.assertEqual(ok.personal().personal_owner, "o")
        self.assertIsNone(lc.MaintenancePolicy("x", adjudicate=True).personal())
        path = self.root / "policy.json"
        path.write_text(json.dumps({"authorized_by": "x", "recheck": True}))
        path.chmod(0o644)
        with self.assertRaises(PermissionError):
            lc.MaintenancePolicy.from_file(path)
        path.chmod(0o600)
        self.assertTrue(lc.MaintenancePolicy.from_file(path).recheck)

    # -- command ---------------------------------------------------------------------------
    def run_cli(self, command, payload, *flags):
        stdin = type("In", (), {"buffer": io.BytesIO(json.dumps(payload).encode())})()
        out, err = io.StringIO(), io.StringIO()
        argv = [command, "--native", str(self.root / "store.db"), "--namespace", "demo",
                "--workspace", "desk", "--state", str(self.root / "cli-state"), *flags]
        with patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), patch.dict(os.environ, {"PALIMPSEST_COGNITION_TOKEN": self.token}):
            code = lc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_command_runs_the_lifecycle(self):
        code, _, err = self.run_cli("bind", {"set_id": "s", "ids": self.ids[:1], "request_id": "r"})
        self.assertEqual(code, 2)
        self.assertIn("refused", err)
        code, out, _ = self.run_cli("bind", {"set_id": "s", "ids": self.ids[:1], "request_id": "r"}, "--confirm")
        self.assertEqual((code, json.loads(out)["status"]), (0, "bound"))
        code, out, _ = self.run_cli("output", {"set_id": "s"})
        self.assertEqual((code, json.loads(out)["items"][0]["id"]), (0, self.ids[0]))
        self.store.forget(self.ids[0])
        code, out, _ = self.run_cli("recheck", {"set_id": "s"})
        self.assertEqual((code, json.loads(out)["status"]), (1, "invalidated"))
        code, out, _ = self.run_cli("tick", {})
        self.assertEqual(json.loads(out), {"status": "disabled"})
        self.assertEqual((self.root / "cli-state").stat().st_mode & 0o777, 0o700)


class MaintenanceAdjudication(unittest.TestCase):
    def setUp(self):
        from palimpsest.candidate_adjudication import CandidateAdjudicator
        from palimpsest.opensearch_authority import OpenSearchAuthority
        from palimpsest.opensearch_candidates import OpenSearchCandidateService

        from tests.test_opensearch_authority import Embeddings
        from tests.test_opensearch_protected_review import SearchFixture

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store.db", "demo", "desk")
        self.store.remember("Paper label release version 1.", "user")
        self.token = CredentialRegistry(self.store).provision("one", "test", "desk")["token"]
        repo = OpenSearchAggregate(SearchFixture("cands", index_uuid="c"), "demo", "desk")
        repo.initialize()
        self.service = OpenSearchCandidateService(repo)
        self.authority = OpenSearchAuthority(SearchFixture("auth", index_uuid="a"), Embeddings(), "demo", "desk")
        self.authority.initialize()
        self.adjudicator = CandidateAdjudicator(self.service, self.authority)
        self.clock = Clock()
        self.state = lc.State(lc.open_private_db(self.root / "state"))
        self.addCleanup(self.state.close)

    def engine(self, **policy):
        return lc.Engine(c.Native(self.store, self.token), lc.SQLiteWorkingSets(self.state), self.state,
                         policy=lc.MaintenancePolicy("operator-one", adjudicate=True, interval_s=60, max_items=2,
                                                     **policy),
                         adjudicator=self.adjudicator, clock=self.clock)

    def capture(self, turn, fact, owner="owner-one"):
        return self.service.capture(turn, "source " + turn, [fact], request_id="cap-" + turn,
                                    owner_actor=owner)["candidates"][0]["id"]

    def test_evaluation_only_policy_never_decides(self):
        cid = self.capture("t1", "Orchid shelf is green.")
        report = self.engine().tick()["adjudicate"]
        self.assertEqual(report, [{"candidate_id": cid, "status": "evaluated", "recommendation": "unique"}])
        self.assertEqual(self.service.inspect(cid)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid shelf", 5), [])

    def test_commit_requires_explicit_personal_policy_and_is_incremental(self):
        ids = [self.capture(f"t{n}", f"Orchid fact number {n}.") for n in range(3)]
        foreign = self.capture("t9", "Orchid foreign fact.", owner="someone-else")
        engine = self.engine(approve_unique=True, personal_owner="owner-one")
        first = engine.tick()["adjudicate"]
        self.assertEqual(len(first), 2)  # bounded window
        self.clock.now += 1  # a partial pass resumes at once, from the persisted cursor
        second = engine.tick()["adjudicate"]
        self.assertEqual(len(second), 2)
        statuses = {r["candidate_id"]: r["status"] for r in first + second}
        self.assertEqual(statuses[foreign], "held")
        self.assertEqual({self.service.inspect(c_)["status"] for c_ in ids}, {"approved"})
        self.assertEqual(self.service.inspect(foreign)["status"], "pending")
        # After a completed pass the job rests for the policy interval, then only revisits pending work.
        self.assertEqual(engine.tick()["adjudicate"], [])
        self.clock.now += 61
        again = engine.tick()["adjudicate"]
        self.assertEqual([r["candidate_id"] for r in again], [foreign])

    def test_capture_hook_queues_without_granting_anything(self):
        cid = self.capture("t1", "Orchid shelf is green.")
        engine = self.engine()
        lc.Hooks(engine).candidate_captured(cid)
        self.assertEqual(self.state.dequeue("adjudicate", 5), [cid])
        report = engine.tick()["adjudicate"]
        self.assertEqual(report[0]["status"], "evaluated")
        self.assertEqual(self.state.dequeue("adjudicate", 5), [])
        self.assertEqual(self.service.inspect(cid)["status"], "pending")

    def test_one_failing_candidate_does_not_stop_the_batch(self):
        a = self.capture("t1", "Orchid fact one.")
        b = self.capture("t2", "Orchid fact two.")
        engine = self.engine(approve_unique=True, personal_owner="owner-one")
        real = self.adjudicator.adjudicate

        def flaky(cid, policy):
            if cid == min(a, b):
                raise RuntimeError("private detail")
            return real(cid, policy)

        with patch.object(self.adjudicator, "adjudicate", side_effect=flaky):
            report = engine.tick()["adjudicate"]
        by_id = {r["candidate_id"]: r["status"] for r in report}
        self.assertEqual(by_id[min(a, b)], "error:RuntimeError")
        self.assertEqual(by_id[max(a, b)], "adjudicated")
        self.assertNotIn("private", json.dumps(report))


class LifecycleMCP(unittest.TestCase):
    def setUp(self):
        try:
            from mcp.server.fastmcp import FastMCP
        except ImportError:
            self.skipTest("MCP 1.x is required")
        from adapters.cognition_lifecycle_mcp import register_lifecycle_tools

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.store = Store(root / "store.db", "demo", "desk")
        self.ident = self.store.remember("Paper label release version 1.", "user")["id"]
        self.store.provenance_repair(self.ident, source_ref="tests/test_cognition_engine_lifecycle.py")
        token = CredentialRegistry(self.store).provision("one", "test", "desk")["token"]
        state = lc.State(lc.open_private_db(root / "state"))
        self.addCleanup(state.close)
        engine = lc.Engine(c.Native(self.store, token), lc.SQLiteWorkingSets(state), state, clock=Clock())
        self.server = FastMCP("lifecycle")
        self.names = register_lifecycle_tools(self.server, engine)
        self.assertEqual(register_lifecycle_tools(FastMCP("none"), None), ())

    def call(self, name, args):
        import asyncio

        result = asyncio.run(self.server.call_tool(name, args))
        return result[1] if isinstance(result, tuple) else json.loads(result[0].text)

    def test_lifecycle_refresh_tool_requires_confirmation_and_returns_generation_receipt(self):
        args = {"set_id": "s", "ids": [self.ident], "request_id": "r"}
        self.assertEqual(self.call("lifecycle_bind", {**args, "confirm": True})["generation"], 1)
        result = self.call("lifecycle_refresh", {"set_id": "s", "ids": [self.ident],
                                                   "expected_generation": 1,
                                                   "request_id": "refresh", "confirm": True})
        self.assertEqual((result["status"], result["generation"]), ("bound", 2))

    def test_tools_need_explicit_confirmation_and_serve_only_exact_output(self):
        from mcp.server.fastmcp.exceptions import ToolError

        args = {"set_id": "s", "ids": [self.ident], "request_id": "r"}
        with self.assertRaises(ToolError):
            self.call("lifecycle_bind", args)
        self.assertEqual(self.call("lifecycle_status", {"set_id": "s"})["status"], "not_found")
        self.assertEqual(self.call("lifecycle_bind", {**args, "confirm": True})["status"], "bound")
        self.assertEqual(self.call("lifecycle_output", {"set_id": "s"})["items"][0]["id"], self.ident)
        self.assertEqual(self.call("lifecycle_tick", {}), {"status": "disabled"})
        self.store.forget(self.ident)
        out = self.call("lifecycle_output", {"set_id": "s"})
        self.assertEqual(out["status"], "invalidated")
        self.assertNotIn("items", out)
        with self.assertRaises(ToolError):
            self.call("lifecycle_forget", {"set_id": "s", "request_id": "f"})
        self.assertEqual(self.call("lifecycle_forget", {"set_id": "s", "request_id": "f", "confirm": True}),
                         {"status": "forgotten", "set_id": "s"})
        self.assertEqual(len(self.names), 8)


class SQLiteLifecycle(LifecycleBase, unittest.TestCase):
    def make_store(self, state):
        return lc.SQLiteWorkingSets(state)

    def test_sqlite_request_ids_are_bound(self):
        store = self.engine.store
        store.create("w", {"state": "active"}, request_id="a")
        self.assertEqual(store.create("w", {"state": "active"}, request_id="a")["revision"], 1)
        with self.assertRaises(lc.WorkingSetConflict):
            store.create("w", {"state": "active"}, request_id="b")
        store.update("w", expected_revision=1, changes={"x": 1}, request_id="u")
        self.assertEqual(store.update("w", expected_revision=1, changes={"x": 1}, request_id="u")["revision"], 2)
        with self.assertRaises(lc.WorkingSetConflict):
            store.update("w", expected_revision=1, changes={"x": 2}, request_id="v")


class OpenSearchLifecycle(LifecycleBase, unittest.TestCase):
    def make_store(self, state):
        if "aggregate" not in self.backend_state:
            repo = OpenSearchAggregate(Fixture(), "demo", "desk")
            repo.initialize()
            self.backend_state["aggregate"] = repo
        return lc.OpenSearchWorkingSets(self.backend_state["aggregate"])

    def test_records_are_scoped_pending_cas_aggregates_without_sqlite_records(self):
        self.bind()
        repo = self.backend_state["aggregate"]
        (doc,) = repo.backend.docs.values()
        row = doc["_source"]
        self.assertEqual((row["namespace"], row["workspace"], row["status"]), ("demo", "desk", "pending"))
        self.assertTrue(row["resource_id"].startswith("cogws-"))
        self.assertNotIn("set-a", row["resource_id"])
        self.assertNotIn("Paper label", json.dumps(row))
        with self.assertRaises(sqlite3.OperationalError):  # records are not mirrored locally
            self.engine.state.db.execute("SELECT * FROM cog_lc_sets_missing")
        self.assertEqual(self.engine.state.db.execute("SELECT count(*) FROM cog_lc_sets").fetchone()[0], 0)

    def test_working_set_lives_across_a_lost_local_schedule(self):
        self.bind()
        self.store.forget(self.ids[0])
        self.engine.state.close()
        # A fresh private directory has no schedule, but the durable record and exact checks remain.
        self.root_state = self.root / "state2"
        state = lc.State(lc.open_private_db(self.root_state))
        self.addCleanup(state.close)
        engine = lc.Engine(c.Native(self.store, self.token), self.make_store(state), state, clock=self.clock)
        self.assertEqual(engine.recheck("set-a")["status"], "invalidated")

    def test_foreign_or_tampered_readback_is_refused(self):
        self.bind()
        repo = self.backend_state["aggregate"]
        other = lc.OpenSearchWorkingSets(repo)
        repo.update(other._resource("set-a"), expected_revision=1, changes={"set_id": "other"},
                    request_id="tamper")
        with self.assertRaisesRegex(RuntimeError, "did not match its scope"):
            other.get("set-a")
        with self.assertRaisesRegex(RuntimeError, "did not match its scope"):
            self.engine.recheck("set-a")


if __name__ == "__main__":
    unittest.main()
