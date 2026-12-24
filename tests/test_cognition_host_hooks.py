"""Operator-provisioned lifecycle host wiring, over real disposable Stores and aggregates."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest.candidate_adjudication import CandidateAdjudicator
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.security import CredentialRegistry

from palimpsest import cognition as c
from palimpsest import cognition_lifecycle as lc
from palimpsest.domains.cognition import materialization as mat
from palimpsest.store import Store
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import SearchFixture

ACTOR = "owner-one"


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class HostBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store.db", "demo", "desk")
        self.ids = [self.store.remember(f"Paper label release version {i}.", "user")["id"] for i in (1, 2, 3)]
        for ident in self.ids:
            self.store.provenance_repair(ident, source_ref="tests/test_cognition_host_hooks.py")
        self.token = CredentialRegistry(self.store).provision("one", "test", "desk")["token"]
        self.clock = Clock()
        self.state = lc.State(lc.open_private_db(self.root / "state"))
        self.addCleanup(self.state.close)

    def engine(self, adjudicator=None, **policy):
        base = dict(recheck=True, interval_s=3600, max_items=8)
        policy = lc.MaintenancePolicy("operator-one", **{**base, **policy})
        return lc.Engine(c.Native(self.store, self.token), lc.SQLiteWorkingSets(self.state), self.state,
                         policy=policy, adjudicator=adjudicator, clock=self.clock,
                         materializer=mat.Materializer(self.root / "state"))

    def bind(self, engine, ids, name):
        return engine.bind(name, ids, confirm=True, request_id="r-" + name)


class StoreWiring(HostBase):
    def test_nothing_is_enrolled_by_construction(self):
        engine = self.engine()
        host = lc.LifecycleHost(engine)
        self.assertIs(type(host.hooks), lc.Hooks)
        for name in ("forget", "correct"):
            self.assertNotIn(name, vars(self.store))
        self.assertEqual(self.bind(engine, self.ids[:1], "a")["status"], "bound")
        self.store.forget(self.ids[0])  # nothing is hooked: the set is not made due
        self.assertEqual(engine.tick()["recheck"], [])

    def test_forget_and_correct_make_only_the_pinning_sets_due_and_tick_invalidates(self):
        engine = self.engine()
        for n, ident in enumerate(self.ids):
            self.bind(engine, [ident], f"set-{n}")
        with lc.LifecycleHost(engine).attach_store(self.store) as host:
            forgotten = self.store.forget(self.ids[0])
            self.assertEqual(forgotten["status"], "deleted")  # result is unchanged
            corrected = self.store.correct(self.ids[1], "Paper label release version 9.", "user")
            self.assertNotEqual(corrected["id"], self.ids[1])
            report = host.tick()["recheck"]
            self.assertEqual(report, [{"set_id": "set-0", "status": "invalidated"},
                                      {"set_id": "set-1", "status": "invalidated"}])
            self.assertEqual(engine.store.get("set-2")["state"], "active")
            self.assertIsNone(engine.state.schedule("set-0"))  # cleanup: schedule released
            self.assertEqual(engine.output("set-2")["status"], "ok")

    def test_forget_cascade_marks_every_affected_pin(self):
        engine = self.engine()
        self.bind(engine, [self.ids[1]], "child")
        parent = self.store.remember("Paper label base fact.", "user")["id"]
        self.store.provenance_repair(parent, source_ref="tests/test_cognition_host_hooks.py")
        self.bind(engine, [parent], "parent")
        child = self.store.correct(parent, "Paper label base fact revised.", "user")["id"]
        self.store.provenance_repair(child, source_ref="tests/test_cognition_host_hooks.py")
        self.bind(engine, [child], "revised")
        with lc.LifecycleHost(engine).attach_store(self.store) as host:
            result = self.store.forget(parent)
            self.assertIn(child, result["affected_ids"])
            statuses = {r["set_id"]: r["status"] for r in host.tick()["recheck"]}
        self.assertEqual(statuses, {"parent": "invalidated", "revised": "invalidated"})
        self.assertEqual(engine.store.get("child")["state"], "active")

    def test_teardown_is_per_instance_and_leaves_no_class_patch(self):
        original = (Store.forget, Store.correct)
        engine = self.engine()
        other = Store(self.root / "store.db", "demo", "desk")
        self.bind(engine, self.ids[:1], "a")
        host = lc.LifecycleHost(engine).attach_store(self.store)
        self.assertEqual((Store.forget, Store.correct), original)
        self.assertIn("forget", vars(self.store))
        self.assertNotIn("forget", vars(other))
        other.correct(self.ids[0], "Paper label release version 8.", "user")  # a sibling instance is not hooked
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])
        host.close()
        host.close()  # idempotent
        for name in ("forget", "correct"):
            self.assertNotIn(name, vars(self.store))
        self.assertEqual((Store.forget, Store.correct), original)
        self.store.forget(self.ids[1])
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])
        with self.assertRaises(RuntimeError):
            host.tick()
        with self.assertRaises(RuntimeError):
            host.attach_store(self.store)

    def test_double_install_is_refused_and_teardown_restores_a_prior_instance_wrapper(self):
        engine = self.engine()
        seen = []
        prior = self.store.forget

        def mine(ident, *args, **kwargs):
            seen.append(ident)
            return prior(ident, *args, **kwargs)

        self.store.forget = mine
        hooks = lc.Hooks(engine)
        undo = hooks.install(self.store)
        with self.assertRaises(RuntimeError):
            hooks.install(self.store)
        self.store.forget(self.ids[0])
        self.assertEqual(seen, [self.ids[0]])  # the operator's own wrapper still runs
        undo()
        undo()
        self.assertIs(vars(self.store)["forget"], mine)

    def test_a_wrapper_added_on_top_survives_teardown_as_an_inert_passthrough(self):
        engine = self.engine()
        self.bind(engine, self.ids[:1], "a")
        undo = lc.Hooks(engine).install(self.store)
        outer_inner = self.store.forget
        calls = []
        self.store.forget = lambda *a, **k: (calls.append(a), outer_inner(*a, **k))[1]
        undo()
        self.store.forget(self.ids[0])
        self.assertEqual(calls, [(self.ids[0],)])
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])  # no stale hook fired

    def test_read_only_foreign_scope_and_foreign_database_stores_are_refused(self):
        engine = self.engine()
        hooks = lc.Hooks(engine)
        read_only = Store(self.root / "store.db", "demo", "desk", read_only=True, initialize=False)
        with self.assertRaises(PermissionError):
            hooks.install(read_only)
        with self.assertRaises(PermissionError):
            hooks.install(Store(self.root / "store.db", "demo", "other-desk"))
        with self.assertRaises(PermissionError):
            hooks.install(Store(self.root / "elsewhere.db", "demo", "desk"))
        with self.assertRaises(PermissionError):  # the engine's own read-only source copy is never wrapped
            hooks.install(engine.source._store)
        for candidate in (read_only, engine.source._store):
            self.assertNotIn("forget", vars(candidate))
        with self.assertRaises(PermissionError):
            read_only.forget(self.ids[0])

    def test_failing_hook_and_failing_store_call_are_isolated(self):
        engine = self.engine()
        self.bind(engine, self.ids[:1], "a")
        hooks = lc.Hooks(engine)
        undo = hooks.install(self.store)
        self.addCleanup(undo)
        with patch.object(engine.state, "mark_due", side_effect=RuntimeError("private detail")):
            self.assertEqual(self.store.forget(self.ids[2])["status"], "deleted")
        with self.assertRaises(ValueError):  # a refused call marks nothing
            self.store.forget("does-not-exist")
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])
        self.store.forget(self.ids[0], request_id="same")
        self.store.forget(self.ids[0], request_id="same")  # replay is harmless
        self.assertEqual(engine.tick()["recheck"], [{"set_id": "a", "status": "invalidated"}])

    def test_calls_from_other_threads_are_deferred_to_the_owner(self):
        engine = self.engine()
        self.bind(engine, self.ids[:1], "a")
        host = lc.LifecycleHost(engine).attach_store(self.store)
        self.addCleanup(host.close)
        errors = []

        def work():
            try:
                self.assertEqual(self.store.forget(self.ids[0])["status"], "deleted")
                self.assertEqual(lc.Hooks(engine).evidence_changed([self.ids[0]]), [])
                with self.assertRaises(RuntimeError):
                    host.tick()
                self.assertEqual(engine.drain(), 0)  # only the owner applies the inbox
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=work)
        worker.start()
        worker.join()
        self.assertEqual(errors, [])
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])
        self.assertEqual(host.tick()["recheck"], [{"set_id": "a", "status": "invalidated"}])

    def test_inbox_overflow_wakes_every_set_instead_of_losing_work(self):
        engine = self.engine()
        self.bind(engine, self.ids[:1], "a")
        with patch.object(lc, "MAX_INBOX", 1):
            worker = threading.Thread(target=lambda: [engine.defer("evidence", ("unrelated",)) for _ in range(3)])
            worker.start()
            worker.join()
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), [])
        self.assertEqual(engine.drain(), 1)
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), ["a"])

    def test_failed_drain_stays_bounded_during_concurrent_refill(self):
        engine = self.engine()
        self.bind(engine, self.ids[:1], "a")

        def refill(*args):
            engine.defer("evidence", ("another",))
            raise RuntimeError("temporary failure")

        with patch.object(lc, "MAX_INBOX", 1):
            engine.defer("evidence", ("unrelated",))
            with patch.object(engine.state, "mark_due", side_effect=refill), self.assertRaises(RuntimeError):
                engine.drain()
            self.assertEqual(engine.drain(), 1)
        self.assertEqual(engine.state.due(engine.owner(), self.clock.now, 8), ["a"])

    def test_policy_gates_the_tick_and_expiry_ends_it(self):
        engine = self.engine(recheck=False)
        self.bind(engine, self.ids[:1], "a")
        with lc.LifecycleHost(engine).attach_store(self.store) as host:
            self.store.forget(self.ids[0])
            self.assertEqual(host.tick()["recheck"], [])  # hook scheduled, policy did not authorize a check
            self.assertEqual(engine.store.get("a")["state"], "active")
        expired = self.engine(expires_at=self.clock.now - 1)
        self.assertEqual(lc.LifecycleHost(expired).tick(), {"status": "disabled"})
        unpolicied = lc.Engine(c.Native(self.store, self.token), lc.SQLiteWorkingSets(self.state), self.state,
                               clock=self.clock)
        self.assertEqual(lc.LifecycleHost(unpolicied).tick(), {"status": "disabled"})

    def test_derived_state_is_cleaned_up_after_a_hooked_forget_and_tick(self):
        engine = self.engine(timeline=True)
        self.bind(engine, self.ids[:2], "a")
        with lc.LifecycleHost(engine).attach_store(self.store) as host:
            host.tick()
            self.assertTrue(engine.materializer.exists("a"))
            self.store.correct(self.ids[0], "Paper label release version 7.", "user")
            self.assertEqual(host.tick()["recheck"], [{"set_id": "a", "status": "invalidated"}])
            self.assertFalse(engine.materializer.exists("a"))
        self.assertEqual(engine.state.set_ids(), [])


class CandidateWiring(HostBase):
    def setUp(self):
        super().setUp()
        self.repo = OpenSearchAggregate(SearchFixture("cands", index_uuid="c"), "demo", "desk")
        self.repo.initialize()
        self.service = OpenSearchCandidateService(self.repo)
        self.authority = OpenSearchAuthority(SearchFixture("auth", index_uuid="a"), Embeddings(), "demo", "desk")
        self.authority.initialize()
        self.adjudicator = CandidateAdjudicator(self.service, self.authority)
        self.engine_ = self.engine(adjudicator=self.adjudicator, recheck=False, adjudicate=True)

    def queued(self):
        return self.state.dequeue("adjudicate", 50)

    def consent(self, actor=ACTOR, state="active", expected=0):
        return self.service.capture_consent_set(actor=actor, state=state, denied_categories=[],
                                                retention="durable", existing_history="retain",
                                                source="fixture", expected_version=expected)

    def test_successful_capture_and_automatic_capture_queue_matching_scope_ids(self):
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.addCleanup(host.close)
        manual = self.service.capture("t1", "source one", ["Orchid shelf is green."], request_id="cap-1",
                                      owner_actor=ACTOR)
        version = self.consent()["version"]
        auto = self.service.capture_automatic("t2", "source two", ["Orchid pot is blue.", "Orchid soil is dry."],
                                              request_id="cap-2", owner_actor=ACTOR,
                                              expected_consent_actor=ACTOR, expected_consent_version=version)
        want = sorted([manual["candidates"][0]["id"], *[x["id"] for x in auto["candidates"]]])
        self.assertEqual(self.queued(), want)
        # Reporting grants nothing: still pending, and without personal policy nothing is decided.
        report = host.tick()["adjudicate"]
        self.assertEqual({r["status"] for r in report}, {"evaluated"})
        for ident in want:
            self.assertEqual(self.service.inspect(ident)["status"], "pending")
        self.assertEqual(self.authority.search("Orchid", 5), [])

    def test_replay_is_idempotent(self):
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.addCleanup(host.close)
        args = ("t1", "source one", ["Orchid shelf is green."])
        first = self.service.capture(*args, request_id="cap-1", owner_actor=ACTOR)
        self.assertEqual(self.service.capture(*args, request_id="cap-1", owner_actor=ACTOR), first)
        self.assertEqual(self.queued(), [first["candidates"][0]["id"]])

    def test_consent_refusals_report_nothing(self):
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.addCleanup(host.close)
        auto = dict(request_id="cap", owner_actor=ACTOR, expected_consent_actor=ACTOR)
        with self.assertRaises(PermissionError):  # no explicit consent receipt exists
            self.service.capture_automatic("t1", "s", ["Orchid a."], expected_consent_version=1, **auto)
        with self.assertRaises(PermissionError):  # hermes-turn manual capture needs a consent binding
            self.service.capture("t1", "s", ["Orchid a."], request_id="hermes-turn:x", owner_actor=ACTOR)
        version = self.consent()["version"]
        with self.assertRaises(PermissionError):  # stale version
            self.service.capture_automatic("t1", "s", ["Orchid a."], expected_consent_version=version + 1, **auto)
        self.service.capture_consent_set(actor=ACTOR, state="paused", denied_categories=[], retention="durable",
                                         existing_history="retain", source="fixture", expected_version=version)
        with self.assertRaises(PermissionError):
            self.service.capture("t1", "s", ["Orchid a."], request_id="cap-p", owner_actor=ACTOR)
        self.assertEqual(self.queued(), [])
        self.service.capture_consent_set(actor=ACTOR, state="revoked", denied_categories=[], retention="durable",
                                         existing_history="retain", source="fixture", expected_version=version + 1)
        with self.assertRaises(PermissionError):
            self.service.capture_automatic("t1", "s", ["Orchid a."], expected_consent_version=version + 2, **auto)
        self.assertEqual(self.queued(), [])

    def test_failed_capture_after_admission_reports_nothing(self):
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.addCleanup(host.close)
        real = self.repo.create
        calls = []

        def flaky(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:  # the turn committed, the first candidate did not
                raise ConnectionError("synthetic outage")
            return real(*args, **kwargs)

        with patch.object(self.repo, "create", side_effect=flaky), self.assertRaises(ConnectionError):
            self.service.capture("t1", "s", ["Orchid a."], request_id="cap", owner_actor=ACTOR)
        self.assertEqual(self.queued(), [])

    def test_other_scope_services_are_refused_and_foreign_events_are_dropped(self):
        other_repo = OpenSearchAggregate(SearchFixture("other", index_uuid="o"), "demo", "other-desk")
        other_repo.initialize()
        other = OpenSearchCandidateService(other_repo)
        host = lc.LifecycleHost(self.engine_)
        with self.assertRaises(PermissionError):
            host.attach_candidates(other)
        self.assertEqual(other._capture_observers, [])
        other.capture("t1", "s", ["Orchid foreign."], request_id="cap", owner_actor=ACTOR)
        self.assertEqual(self.queued(), [])
        # A same-scope observer still drops an event that names another scope.
        host.attach_candidates(self.service)
        self.addCleanup(host.close)
        (observer,) = self.service._capture_observers
        observer({"namespace": "demo", "workspace": "other-desk", "candidate_ids": ("candidate-" + "a" * 64,)})
        observer({"namespace": "demo", "workspace": "desk", "candidate_ids": ("not-a-candidate", 7)})
        self.assertEqual(self.queued(), [])
        # An engine without an adjudicator has nowhere to queue.
        with self.assertRaises(TypeError):
            lc.Hooks(self.engine()).install_candidates(self.service)

    def test_observer_failure_is_isolated_and_teardown_is_per_instance(self):
        sibling = OpenSearchCandidateService(self.repo)
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.assertEqual(sibling._capture_observers, [])
        with patch.object(self.engine_.state, "enqueue", side_effect=RuntimeError("private detail")):
            captured = self.service.capture("t1", "s", ["Orchid a."], request_id="cap", owner_actor=ACTOR)
        self.assertEqual(captured["candidates"][0]["status"], "pending")  # capture result is intact
        sibling.capture("t2", "s", ["Orchid b."], request_id="cap-b", owner_actor=ACTOR)
        self.assertEqual(self.queued(), [])
        host.close()
        self.assertEqual(self.service._capture_observers, [])
        self.service.capture("t3", "s", ["Orchid c."], request_id="cap-c", owner_actor=ACTOR)
        self.assertEqual(self.queued(), [])
        self.assertNotIn("_capture_observers", vars(OpenSearchCandidateService))  # instance state only

    def test_capture_from_another_thread_is_deferred_to_the_owner(self):
        host = lc.LifecycleHost(self.engine_).attach_candidates(self.service)
        self.addCleanup(host.close)
        out, errors = [], []

        def work():
            try:
                out.append(self.service.capture("t1", "s", ["Orchid a."], request_id="cap", owner_actor=ACTOR))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=work)
        worker.start()
        worker.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.queued(), [])
        report = host.tick()["adjudicate"]
        self.assertEqual([r["candidate_id"] for r in report], [out[0]["candidates"][0]["id"]])
        self.assertEqual(self.queued(), [])  # acknowledged after evaluation

    def test_commit_only_for_the_policys_personal_owner_even_when_reported(self):
        engine = self.engine(adjudicator=self.adjudicator, recheck=False, adjudicate=True,
                             approve_unique=True, personal_owner=ACTOR)
        host = lc.LifecycleHost(engine).attach_candidates(self.service)
        self.addCleanup(host.close)
        mine = self.service.capture("t1", "s1", ["Orchid shelf is green."], request_id="c1", owner_actor=ACTOR)
        theirs = self.service.capture("t2", "s2", ["Orchid pot is blue."], request_id="c2", owner_actor="someone-else")
        status = {r["candidate_id"]: r["status"] for r in host.tick()["adjudicate"]}
        self.assertEqual(status[mine["candidates"][0]["id"]], "adjudicated")
        self.assertEqual(status[theirs["candidates"][0]["id"]], "held")
        self.assertEqual(self.service.inspect(theirs["candidates"][0]["id"])["status"], "pending")


class NoToolAuthority(HostBase):
    def test_lifecycle_tools_accept_neither_policy_nor_authorization(self):
        try:
            from mcp.server.fastmcp import FastMCP
        except ImportError:
            self.skipTest("MCP 1.x is required")
        import asyncio

        from adapters.cognition_lifecycle_mcp import register_lifecycle_tools

        engine = self.engine(recheck=False)
        server = FastMCP("lifecycle")
        names = register_lifecycle_tools(server, engine)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        self.assertEqual(set(tools), set(names))
        forbidden = {"policy", "authorized_by", "authorization", "adjudicate", "approve_unique", "personal_owner",
                     "install", "store", "service", "attach"}
        for tool in tools.values():
            self.assertFalse(forbidden & set(tool.inputSchema.get("properties", {})), tool.name)
        # A policy smuggled in as a tool argument cannot change what the engine was built with.
        try:
            asyncio.run(server.call_tool("lifecycle_tick", {"authorized_by": "x", "recheck": True}))
        except Exception:
            pass
        quiet = lc.Engine(c.Native(self.store, self.token), lc.SQLiteWorkingSets(self.state), self.state,
                          clock=self.clock)
        other = FastMCP("quiet")
        register_lifecycle_tools(other, quiet)
        try:
            result = asyncio.run(other.call_tool("lifecycle_tick", {"authorized_by": "x", "recheck": True}))
        except Exception:
            result = None
        if result is not None:
            payload = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
            self.assertEqual(payload, {"status": "disabled"})
        self.assertIsNone(quiet.policy)
        for name in ("attach_store", "attach_candidates", "install"):
            self.assertFalse(hasattr(quiet, name))


if __name__ == "__main__":
    unittest.main()
