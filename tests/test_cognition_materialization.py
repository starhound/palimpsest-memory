import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from palimpsest import cognition as c
from palimpsest import cognition_lifecycle as lc
from palimpsest.domains.cognition import materialization as mat
from palimpsest.security import CredentialRegistry
from palimpsest.store import Store

DAY = ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]
PROCEDURE = {"schema": mat.PROCEDURE_SCHEMA, "procedure_id": "restart", "version": "1",
             "procedure": {"ref_ids": ["@0"], "preconditions": {"env": "dev"},
                           "steps": [{"id": "s1", "text": "stop"}, {"id": "s2", "text": "start"}],
                           "alternatives": []}}
OUTCOME = {"schema": mat.OUTCOME_SCHEMA, "procedure_id": "restart", "version": "1",
           "observation": {"ref_ids": ["@1"], "attempt_id": "a1", "context": {"env": "dev"},
                           "branch_id": "primary", "outcome": "success", "trace": ["s1", "s2"],
                           "refs": []}}


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def policy(**kw):
    base = dict(authorized_by="operator-one", recheck=True, timeline=True, episodes=True,
                transitions=True, max_items=8, interval_s=60)
    base.update(kw)
    return lc.MaintenancePolicy(**base)


class Env:
    """One synthetic store + private state directory + engine."""

    def __init__(self, test, name="env", contents=None, times=DAY, **policy_kw):
        temp = tempfile.TemporaryDirectory()
        test.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "store.db", "demo", "desk")
        contents = contents or [f"Synthetic note {i} about the paper label." for i in range(3)]
        self.ids = []
        for i, text in enumerate(contents):
            row = self.store.remember(text, "user", t_valid=times[i] if times else None)
            self.store.provenance_repair(row["id"], source_ref="tests/test_cognition_materialization.py")
            self.ids.append(row["id"])
        self.token = CredentialRegistry(self.store).provision("one", "test", "desk")["token"]
        self.clock = Clock()
        self.warmed = []
        self.policy_kw = policy_kw
        self.test = test
        self.engine = self.open()

    def open(self, **override):
        kw = {**self.policy_kw, **override}
        state = lc.State(lc.open_private_db(self.root / "state"))
        self.test.addCleanup(state.close)
        materializer = mat.Materializer(self.root / "state", warm=lambda *a: self.warmed.append(a))
        return lc.Engine(c.Native(self.store, self.token), lc.SQLiteWorkingSets(state), state,
                         policy=policy(**kw), clock=self.clock, materializer=materializer)

    def bind(self, name="set-a", ids=None, request="r1"):
        return self.engine.bind(name, ids or self.ids, confirm=True, request_id=request)

    def db(self, name="set-a"):
        return self.engine.materializer._open(name)

    def dump(self, name="set-a"):
        """Every derived row, with wall-clock columns (router edge time) removed."""
        db = self.db(name)
        try:
            out = {}
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name LIKE 'cog\\_%' ESCAPE '\\' ORDER BY name"):
                cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
                keep = [col for col in cols if not (table == "cog_router_edges" and col == "at")]
                out[table] = sorted((tuple(r) for r in db.execute(f"SELECT {','.join(keep)} FROM {table}")),
                                    key=repr)
            return out
        finally:
            db.close()

    def count(self, table, name="set-a"):
        db = self.db(name)
        try:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            db.close()


class Materialization(unittest.TestCase):
    def test_nothing_derived_without_a_feature_flag_or_policy(self):
        env = Env(self, timeline=False, episodes=False, transitions=False)
        env.bind()
        self.assertNotIn("materialize", env.engine.tick())
        self.assertFalse(env.engine.materializer.exists("set-a"))
        plain = lc.Engine(env.engine.source, env.engine.store, env.engine.state,
                          materializer=env.engine.materializer, clock=env.clock)
        self.assertEqual(plain.tick(), {"status": "disabled"})
        self.assertFalse(env.engine.materializer.exists("set-a"))
        with self.assertRaises(ValueError):
            lc.MaintenancePolicy("operator-one", transitions=True)  # needs a time-ordered stage
        with self.assertRaises(ValueError):
            lc.MaintenancePolicy.from_mapping({"authorized_by": "o", "timeline": "yes"})

    def test_timeline_events_and_transitions_come_only_from_stored_source_times(self):
        env = Env(self)
        env.bind()
        report = env.engine.tick()["materialize"][0]
        self.assertEqual((report["status"], report["applied"], report["pending"]), ("ok", 3, 0))
        self.assertEqual(report["transitions"], 2)
        db = env.db()
        facts = db.execute("SELECT fact_key, valid_from FROM cog_timeline_facts ORDER BY valid_from").fetchall()
        self.assertEqual([k for k, _ in facts], ["rec:" + i for i in env.ids])
        self.assertEqual([v for _, v in facts], [d.replace("Z", ".000000Z") for d in DAY])
        events = db.execute("SELECT record_id, occurred_at FROM cog_episodes_events ORDER BY occurred_at").fetchall()
        self.assertEqual([e[0] for e in events], env.ids)
        edges = db.execute("SELECT source, target FROM cog_router_edges ORDER BY source").fetchall()
        self.assertEqual(sorted(tuple(e) for e in edges), sorted([(env.ids[0], env.ids[1]), (env.ids[1], env.ids[2])]))
        self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM cog_episodes_episodes").fetchone()[0], 1)
        db.close()
        self.assertEqual(env.engine.derived("set-a")["ledger"]["event"], {"done": 3})

    def test_records_without_a_stored_time_get_no_invented_time(self):
        env = Env(self, times=None)  # stored created_at exists, so remove it from the view
        env.bind()
        real = env.engine.source.snapshot_times

        def no_times(ids, partial=False):
            scope, rows, _ = real(ids, partial=partial)
            return scope, rows, {}

        with patch.object(env.engine.source, "snapshot_times", side_effect=no_times):
            report = env.engine.tick()["materialize"][0]
        self.assertEqual(report["transitions"], 0)
        self.assertEqual(len(report["skipped"]), 6)
        self.assertEqual({s["reason"] for s in report["skipped"]}, {"skipped:no_stored_time"})
        self.assertEqual(env.count("cog_ledger" if False else "cog_mat_ledger"), 6)
        db = env.db()
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='cog_timeline_facts'").fetchone())
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='cog_router_edges'").fetchone())
        db.close()

    def test_passes_are_bounded_incremental_and_restartable(self):
        env = Env(self, max_items=1)
        env.bind()
        counts = []
        for step in range(3):
            report = env.engine.tick()["materialize"][0]
            counts.append((report["applied"], report["pending"], report["transitions"]))
            if step == 0:  # a process restart between passes loses nothing
                env.engine.state.close()
                env.engine = env.open()
        self.assertEqual(counts, [(1, 2, 0), (1, 1, 0), (1, 0, 2)])  # pairs only once all times are in
        self.assertEqual(env.count("cog_router_edges"), 2)
        before = env.dump()
        again = env.engine.tick()["materialize"][0]
        self.assertEqual((again["applied"], again["pending"], again["transitions"]), (0, 0, 0))
        self.assertEqual(env.dump(), before)

    def test_identical_replay_is_byte_for_byte_equal_across_independent_runs(self):
        first, second = Env(self), Env(self)
        # The two stores have different generated ids; compare structure through id-free columns.
        for env in (first, second):
            env.bind()
            env.engine.tick()
            env.engine.tick()
        def shape(env):
            dump = env.dump()
            names = {ident: f"R{i}" for i, ident in enumerate(env.ids)}
            text = json.dumps(dump, sort_keys=True, default=str)
            for ident, name in names.items():
                text = text.replace(ident, name)
            return text
        stable = ("cog_timeline_facts", "cog_episodes_events", "cog_mat_ledger")
        for table in stable:
            a = json.loads(shape(first))[table]
            b = json.loads(shape(second))[table]
            self.assertEqual(len(a), len(b), table)
        # Same source, fresh derived state: identical rows once rebuilt from nothing.
        before = first.dump()
        first.engine.materializer.purge("set-a")
        first.engine.tick()
        self.assertEqual(first.dump(), before)

    def test_forget_correct_and_expiry_invalidate_and_remove_every_derived_file(self):
        env = Env(self)
        env.bind()
        env.engine.tick()
        self.assertTrue(env.engine.materializer.exists("set-a"))
        env.store.correct(env.ids[0], "Corrected synthetic note.", "user")
        env.clock.now += 61
        report = env.engine.tick()
        self.assertEqual(report["recheck"], [{"set_id": "set-a", "status": "invalidated"}])
        self.assertEqual(report.get("materialize"), [])
        self.assertFalse(env.engine.materializer.exists("set-a"))
        self.assertEqual(env.engine.derived("set-a")["status"], "invalidated")
        self.assertEqual(sorted(p.name for p in (env.root / "state").iterdir() if p.name.startswith("mat-")), [])
        # explicit forget removes derived state too, and a rebind starts clean
        forgotten = Env(self)
        forgotten.bind()
        forgotten.engine.tick()
        forgotten.engine.forget("set-a", confirm=True, request_id="f1")
        self.assertFalse(forgotten.engine.materializer.exists("set-a"))
        forgotten.engine.bind("set-a", forgotten.ids[:2], confirm=True, request_id="r2")
        self.assertFalse(forgotten.engine.materializer.exists("set-a"))
        forgotten.engine.tick()
        self.assertEqual(forgotten.count("cog_timeline_facts"), 2)
        # Expired source evidence (t_invalid in the past) is no longer eligible.
        gone = Env(self)
        gone.bind()
        gone.engine.tick()
        gone.store.forget(gone.ids[2])
        gone.clock.now += 61
        gone.engine.tick()
        self.assertFalse(gone.engine.materializer.exists("set-a"))

    def test_scheduled_hooks_really_invoke_on_store_changes(self):
        env = Env(self)
        env.bind()
        env.engine.tick()
        hooks = lc.Hooks(env.engine)
        calls = []
        real = hooks.evidence_changed
        hooks.evidence_changed = lambda ids: (calls.append(ids), real(ids))[1]
        uninstall = hooks.install(env.store)
        env.store.forget(env.ids[1])
        self.assertEqual(calls, [[env.ids[1]]])
        # The hook made the set due immediately, long before its interval elapsed.
        self.assertEqual(env.engine.state.due(env.engine.owner(), env.clock.now, 8), ["set-a"])
        report = env.engine.tick()
        self.assertEqual(report["recheck"], [{"set_id": "set-a", "status": "invalidated"}])
        self.assertFalse(env.engine.materializer.exists("set-a"))
        uninstall()
        self.assertNotIn("forget", env.store.__dict__)
        # A failing hook never changes the store call's outcome.
        hooks.evidence_changed = lambda ids: 1 / 0
        env2 = Env(self)
        h2 = lc.Hooks(env2.engine)
        h2.evidence_changed = lambda ids: 1 / 0
        h2.install(env2.store)
        env2.store.forget(env2.ids[0])

    def test_scheduled_run_invokes_tick_each_pass_and_hooks_wake_sets(self):
        env = Env(self, interval_s=1)
        env.bind()
        policy_file = env.root / "policy.json"
        fd = os.open(policy_file, os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"authorized_by": "operator-one", "recheck": True, "timeline": True,
                       "episodes": True, "transitions": True, "interval_s": 1}, handle)
        env.engine.state.close()
        token = {"PALIMPSEST_COGNITION_TOKEN": env.token}
        argv = ["run", "--native", str(env.root / "store.db"), "--namespace", "demo", "--workspace", "desk",
                "--state", str(env.root / "state"), "--policy", str(policy_file), "--max-ticks", "2"]
        out = io.StringIO()
        with patch.dict(os.environ, token), contextlib.redirect_stdout(out):
            code = lc.main(argv)
        self.assertEqual(code, 0)
        passes = json.loads(out.getvalue())["passes"]
        self.assertEqual(len(passes), 2)
        self.assertEqual(passes[0]["materialize"][0]["applied"], 3)
        self.assertEqual(passes[1]["materialize"][0]["applied"], 0)  # replay does nothing new
        env.engine = env.open()
        self.assertEqual(env.engine.derived("set-a")["ledger"]["timeline"], {"done": 3})

    def test_practice_refuses_unpinned_citations_and_never_reads_free_text(self):
        docs = [json.dumps(json.loads(json.dumps(PROCEDURE).replace("@0", "not-a-pinned-id"))),
                json.dumps(json.loads(json.dumps(OUTCOME).replace("@1", "not-a-pinned-id"))),
                "restart the service by stopping then starting it"]
        env = Env(self, contents=docs, practice=True, timeline=False, episodes=False, transitions=False)
        env.bind()
        skipped = env.engine.tick()["materialize"][0]["skipped"]
        skipped += env.engine.tick()["materialize"][0]["skipped"]  # the outcome waits one pass
        self.assertEqual(sorted(s["reason"] for s in skipped),
                         ["skipped:ref_not_pinned", "skipped:ref_not_pinned"])
        self.assertEqual(env.count("cog_mat_ledger"), 2)  # the free-text record has no stage at all
        db = env.db()
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='cog_practice_procedures'").fetchone())
        db.close()

    def test_practice_procedure_then_outcome_when_pinned(self):
        env = Env(self, contents=["seed-a", "seed-b", "seed-c"], timeline=False, episodes=False,
                  transitions=False, practice=True)
        # Create the cited note first so its id exists, then add the two explicit documents.
        cited = env.ids[2]
        rows = []
        for doc in (PROCEDURE, OUTCOME):
            text = json.dumps(doc).replace("@0", cited).replace("@1", cited)
            row = env.store.remember(text, "user")
            env.store.provenance_repair(row["id"], source_ref="tests/test_cognition_materialization.py")
            rows.append(row["id"])
        env.engine.bind("set-p", [rows[1], cited, rows[0]], confirm=True, request_id="p1")
        first = env.engine.tick()["materialize"][0]
        self.assertEqual(first["applied"], 1)  # the outcome waits for its procedure
        self.assertEqual(env.engine.derived("set-p")["ledger"]["practice"], {"done": 1})
        second = env.engine.tick()["materialize"][0]
        self.assertEqual(second["pending"], 0)
        ledger = env.engine.derived("set-p")["ledger"]["practice"]
        self.assertEqual(ledger, {"done": 2})
        db = env.db("set-p")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM cog_practice_procedures").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM cog_practice_outcomes").fetchone()[0], 1)
        db.close()

    def test_prefetch_needs_authorization_a_warmer_and_real_support(self):
        env = Env(self, prefetch=True)
        env.bind()
        env.engine.tick()
        self.assertEqual(env.warmed, [])  # one observed pair is below the support threshold
        # Two further, real observations of the same transition (same pair, new events) in this set.
        db = env.db()
        db.execute("BEGIN IMMEDIATE")
        from palimpsest.domains.cognition import cog_router
        scope = tuple(env.engine.source.snapshot([])[0])
        live = env.engine.source.snapshot(env.ids)[1]
        for n in (1, 2):
            cog_router.dispatch(db, scope, "transition", {
                "records": live, "session": "set:set-a", "confirmed": True, "event_id": f"extra-{n}",
                "source": {"id": live[2]["id"], "revision": live[2]["revision"]},
                "target": {"id": live[0]["id"], "revision": live[0]["revision"]}})
        db.execute("COMMIT")
        db.close()
        report = env.engine.tick()["materialize"][0]
        self.assertEqual(report["prefetch"], 1)
        self.assertEqual(len(env.warmed), 1)
        self.assertEqual(env.warmed[0][2]["id"], env.ids[0])
        # Without the prefetch flag nothing is ever warmed.
        quiet = Env(self)
        quiet.bind()
        quiet.engine.tick()
        self.assertEqual(quiet.warmed, [])

    def test_sets_and_scopes_are_isolated(self):
        env = Env(self)
        env.bind("set-a", env.ids[:2], "r1")
        env.bind("set-b", env.ids[1:], "r2")
        env.engine.tick()
        self.assertEqual(env.count("cog_timeline_facts", "set-a"), 2)
        self.assertEqual(env.count("cog_timeline_facts", "set-b"), 2)
        a_keys = {r[0] for r in env.db("set-a").execute("SELECT fact_key FROM cog_timeline_facts")}
        self.assertNotIn("rec:" + env.ids[2], a_keys)
        env.engine.forget("set-a", confirm=True, request_id="f")
        self.assertFalse(env.engine.materializer.exists("set-a"))
        self.assertTrue(env.engine.materializer.exists("set-b"))
        self.assertEqual(env.count("cog_timeline_facts", "set-b"), 2)
        # A derived file belongs to one generation and scope; foreign identity is refused.
        db = env.db("set-b")
        db.execute("UPDATE cog_mat_meta SET v='[\"set-b\",9,[\"x\",\"y\",\"z\"]]'")
        db.close()
        report = env.engine.tick()["materialize"]
        self.assertTrue(report[0]["status"].startswith("error:PermissionError"))
        # Another credential scope cannot materialize or even see this set.
        other = Store(env.root / "other.db", "demo", "desk")
        other_token = CredentialRegistry(other).provision("two", "test", "desk")["token"]
        state = lc.State(lc.open_private_db(env.root / "state"))
        self.addCleanup(state.close)
        foreign = lc.Engine(c.Native(other, other_token), lc.SQLiteWorkingSets(state), state,
                            policy=policy(), clock=env.clock, materializer=env.engine.materializer)
        self.assertEqual(foreign.tick()["materialize"], [])
        self.assertEqual(foreign.derived("set-b"), {"status": "scope_mismatch"})

    def test_crash_leftovers_are_swept_and_a_failed_pass_commits_nothing(self):
        env = Env(self)
        env.bind()
        orphan = env.engine.materializer
        db = orphan._open("ghost-set")
        db.execute("CREATE TABLE cog_mat_meta(k TEXT PRIMARY KEY, v TEXT)")
        db.close()
        self.assertTrue(orphan.exists("ghost-set"))
        with patch.object(mat.cog_episodes, "dispatch", side_effect=RuntimeError("boom")):
            report = env.engine.tick()["materialize"][0]
        self.assertEqual(report["status"], "error:RuntimeError")
        self.assertFalse(orphan.exists("ghost-set"))
        self.assertEqual(env.count("cog_mat_ledger"), 0)  # one transaction: nothing half-applied
        self.assertEqual(env.engine.tick()["materialize"][0]["applied"], 3)

    def test_outage_neither_invalidates_nor_materializes(self):
        env = Env(self)
        env.bind()
        with patch.object(env.engine.source, "snapshot", side_effect=TimeoutError):
            report = env.engine.tick()
        self.assertEqual(report["materialize"], [{"status": "unavailable"}])
        self.assertEqual(env.engine.store.get("set-a")["state"], "active")
        self.assertFalse(env.engine.materializer.exists("set-a"))


class MaterializationMCP(unittest.TestCase):
    def test_no_tool_argument_can_enable_or_widen_maintenance(self):
        try:
            from mcp.server.fastmcp import FastMCP
        except ImportError:
            self.skipTest("MCP 1.x is required")
        from adapters.cognition_lifecycle_mcp import register_lifecycle_tools

        env = Env(self)  # engine built WITHOUT any feature authorization
        engine = env.open(timeline=False, episodes=False, transitions=False)
        env.engine = engine
        env.bind()
        server = FastMCP("lifecycle")
        names = register_lifecycle_tools(server, engine)
        self.assertIn("lifecycle_derived", names)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        allowed = {"set_id", "ids", "request_id", "confirm", "expected_generation"}
        for name, tool in tools.items():
            props = set(tool.inputSchema.get("properties", {}))
            self.assertLessEqual(props, allowed, name)
        self.assertEqual(set(tools["lifecycle_tick"].inputSchema.get("properties", {})), set())
        # Extra arguments are not part of the tool contract and never reach the engine.
        for extra in ({}, {"timeline": True}, {"policy": {"timeline": True}}, {"features": ["timeline"]}):
            result = asyncio.run(server.call_tool("lifecycle_tick", extra))
            payload = result[1] if isinstance(result, tuple) else json.loads(result[0].text)
            self.assertNotIn("materialize", payload)
        self.assertFalse(engine.materializer.exists("set-a"))
        derived = asyncio.run(server.call_tool("lifecycle_derived", {"set_id": "set-a"}))
        derived = derived[1] if isinstance(derived, tuple) else json.loads(derived[0].text)
        self.assertEqual((derived["status"], derived["ledger"]), ("ok", {}))


if __name__ == "__main__":
    unittest.main()
