"""Unattended nine-profile maintenance operator, rehearsed on synthetic authorities.

Authorities are real ``create_authority_app`` instances over in-memory fixtures (see
``test_cognition_remote_maintenance``); only the socket is replaced. No network, no real
credential, no live profile, authority or systemd directory is read or written.
"""
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from palimpsest.authority_client import AuthorityClient
from palimpsest.domains.cognition import maintenance_operator as mo
from palimpsest.domains.cognition import remote_maintenance as rm
from palimpsest.domains.cognition.engine_lifecycle import State, open_private_db
from tests.test_cognition_remote_maintenance import WRITER, Base, Remote
from tests.test_opensearch_protected_review import ProtectedEnvironment

OWNER = "owner-one"
PROFILES = ("default", "editor", "writer", "reader", "reviewer", "research", "tools", "notes", "archive")
REPO = Path(__file__).resolve().parents[1]


class Operator(Base):
    """Nine synthetic profiles with independent names, each with its own authority."""

    def setUp(self):
        super().setUp()
        self.base = self.root.parent / "maintenance"
        self.remotes = {}

    def build(self, profiles=PROFILES, **kwargs):
        for index, profile in enumerate(profiles):
            self.remotes[profile] = Remote(self, self.transport, 15400 + index,
                                           namespace=f"demo/{profile}", workspace=f"work-{profile}")
        return self.generate(profiles, **kwargs)

    def allowlist(self, table):
        path = self.root.parent / "scopes.json"
        path.write_text(json.dumps(table))
        path.chmod(0o600)
        return path

    def table(self):
        return {p: {"endpoint": r.endpoint, "namespace": r.namespace, "workspace": r.workspace}
                for p, r in self.remotes.items()}

    def generate(self, profiles, **kwargs):
        params = {"authorized_by": OWNER, "personal_owner": WRITER, "now": self.clock(), "profiles": profiles,
                  "table": self.table(), **kwargs}
        return mo.generate(self.base, **params)

    def env(self):
        out = {}
        for profile, remote in self.remotes.items():
            read, write = mo.env_names(profile)
            out[read], out[write] = remote.read, remote.write
        return out

    def pass_(self, env=None, **kwargs):
        return mo.tick_all(self.base, self.env() if env is None else env, clock=self.clock,
                           table=kwargs.pop("table", self.table()), **kwargs)

    def by(self, result):
        return {p["profile"]: p for p in result["profiles"]}

    def local(self, profile):
        state = State(open_private_db(self.base / "state" / profile))
        try:
            return state.counts()
        finally:
            state.close()

    def rewrite(self, profile, mutate):
        path = self.base / "profiles" / f"{profile}.json"
        document = json.loads(path.read_text())
        mutate(document["scopes"][0])
        path.write_text(json.dumps(document))
        os.chmod(path, 0o600)


class Generator(Operator):
    def test_nine_private_secret_free_files_and_the_authorized_scope_table(self):
        self.build()
        table = mo.authorized_scopes(self.allowlist(self.table()))
        self.assertEqual(table, self.table())
        self.assertEqual(set(table), set(PROFILES))
        files = sorted((self.base / "profiles").iterdir())
        self.assertEqual(len(files), 9)
        for path in files:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for directory in (self.base, self.base / "profiles", self.base / "state", self.base / "health"):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        text = "".join(p.read_text() for p in files) + (self.base / "maintenance.env.example").read_text()
        for remote in self.remotes.values():
            self.assertNotIn(remote.read, text)
            self.assertNotIn(remote.write, text)
        for profile in PROFILES:
            read, write = mo.env_names(profile)
            self.assertIn(read, text)
            scope = rm.load_deployment(self.base / "profiles" / f"{profile}.json")[0]
            self.assertEqual((scope.read_token_env, scope.write_token_env), (read, write))
            policy = scope.policy
            self.assertEqual((policy.authorized_by, policy.personal_owner), (OWNER, WRITER))
            self.assertTrue(policy.recheck and policy.adjudicate and policy.approve_unique
                            and policy.consolidate_duplicates and policy.practice)
            self.assertFalse(policy.timeline or policy.episodes or policy.transitions or policy.prefetch)
        # All synthetic profiles, generated from a private allowlist, validate as one disjoint deployment.
        real = self.root.parent / "real"
        mo.generate(real, table=table, authorized_by=OWNER, personal_owner=WRITER, now=self.clock())
        scopes = [rm.load_deployment(real / "profiles" / f"{p}.json")[0] for p in PROFILES]
        rm.parse_deployment({"version": rm.DEPLOYMENT_VERSION,
                             "scopes": [json.loads((real / "profiles" / f"{p}.json").read_text())["scopes"][0]
                                        for p in PROFILES]})
        self.assertEqual(len({s.identity for s in scopes}), 9)

    def test_private_scope_file_is_required_and_unambiguous(self):
        row = {"endpoint": "http://127.0.0.1:18001/mcp", "namespace": "demo/a", "workspace": "desk"}
        with patch.object(Path, "home", return_value=self.root.parent):
            with self.assertRaises(mo.OperatorError):
                mo.generate(self.base, authorized_by=OWNER, personal_owner=WRITER)
        for bad in ({}, {"../a": row}, {"a": row, "b": row}, {"a": dict(row, token="bad")},
                    {"a": dict(row, endpoint="https://example.org/mcp")},
                    {"a-b": row, "a_b": dict(row, namespace="demo/b")}):
            with self.subTest(bad=bad), self.assertRaises(mo.OperatorError):
                mo.authorized_scopes(self.allowlist(bad))
        path = self.allowlist({"solo": row})
        path.chmod(0o644)
        with self.assertRaises(mo.OperatorError):
            mo.authorized_scopes(path)
        path.chmod(0o600)
        path.write_text('{"solo": {}, "solo": ' + json.dumps(row) + '}')
        with self.assertRaises(mo.OperatorError):
            mo.authorized_scopes(path)
        self.assertFalse(self.base.exists())

    def test_bounds_and_overwrite_refusals(self):
        self.build(profiles=("writer",))
        for bad in ({"days": 91}, {"days": 0}, {"interval_s": 10}, {"interval_s": 7200}, {"max_items": 33},
                    {"authorized_by": ""}, {"authorized_by": "../x"}, {"personal_owner": ""},
                    {"profiles": ("unknown",)}):
            with self.subTest(bad=bad), self.assertRaises(mo.OperatorError):
                self.generate(bad.get("profiles", ("writer",)), **{k: v for k, v in bad.items() if k != "profiles"})
        with self.assertRaises(mo.OperatorError):
            self.generate(("writer",))  # a file already exists
        renewed = self.generate(("writer",), overwrite=True, now=self.clock() + 86400)
        self.assertEqual(renewed["expires_at"]["writer"], int(self.clock()) + 86400 + 90 * 86400)

    def test_cli_generate_status_and_refusals(self):
        out, err = io.StringIO(), io.StringIO()
        path = self.allowlist({"writer": {"endpoint": "http://127.0.0.1:18001/mcp",
                                          "namespace": "demo/writer", "workspace": "writing"}})
        base = ["--root", str(self.base), "--scopes", str(path)]
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(mo.main(["generate", *base, "--authorized-by", OWNER, "--personal-owner", WRITER,
                                      "--profile", "writer"]), 0)
            self.assertEqual(mo.main(["generate", *base, "--authorized-by", OWNER, "--personal-owner", WRITER,
                                      "--profile", "writer"]), 2)  # refuses to overwrite
            self.assertEqual(mo.main(["generate", *base, "--personal-owner", WRITER]), 2)
        self.assertNotIn(str(self.base), err.getvalue() + out.getvalue())


class Maintenance(Operator):
    def test_model_proposed_candidates_are_approved_or_consolidated_under_policy(self):
        self.build()
        writer = self.remotes["writer"]
        writer.remember("Reading lamp is brass.")
        fresh = writer.capture("t1", "Orchid shelf is green.")
        dup_memory = writer.capture("t2", "Reading lamp is brass.")
        first = writer.capture("t3", "Tea cup is blue.")
        dup_candidate = writer.capture("t4", "Tea cup is blue.")
        for n, profile in enumerate(p for p in PROFILES if p != "writer"):
            self.remotes[profile].capture("t1", f"Private orchid {n} is green.")
        result = self.pass_()
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(all(p["outcome"] == "ok" for p in result["profiles"]))
        self.assertEqual(writer.memories(), ["Orchid shelf is green.", "Reading lamp is brass.", "Tea cup is blue."])
        self.assertEqual(sorted(writer.approved()), sorted([fresh, first]))
        rejected = [r["id"] for r in writer.client.candidate_list(state="rejected", limit=50)["candidates"]]
        self.assertEqual(sorted(rejected), sorted([dup_memory, dup_candidate]))
        self.assertEqual(writer.pending(), [])
        for n, profile in enumerate(p for p in PROFILES if p != "writer"):
            self.assertEqual(self.remotes[profile].memories(), [f"Private orchid {n} is green."])
        # Idempotent: later passes decide nothing twice.
        self.clock.now += 400
        before = list(self.transport.tools)
        self.assertEqual(self.pass_()["status"], "ok")
        self.assertEqual(self.transport.tools[len(before):].count("candidate_approve"), 0)
        self.assertEqual(writer.memories(), ["Orchid shelf is green.", "Reading lamp is brass.", "Tea cup is blue."])

    def test_oversize_candidate_does_not_bypass_the_personal_review_limit(self):
        self.build(profiles=("writer",))
        remote = self.remotes["writer"]
        candidate = remote.capture("t1", "Synthetic review. " * 31)
        self.pass_()
        self.assertEqual(remote.pending(), [candidate])
        self.assertEqual(remote.memories(), [])

    def test_conflicts_other_owners_and_unverifiable_candidates_are_held_for_review(self):
        self.build(profiles=("writer",))
        remote = self.remotes["writer"]
        remote.remember("I like green tea")
        conflict = remote.capture("t1", "I don't like green tea")
        result = self.pass_()
        self.assertEqual(self.by(result)["writer"]["counts"]["held_reasons"], {"no_authorized_action": 1})
        self.assertEqual(remote.pending(), [conflict])
        self.assertEqual(remote.memories(), ["I like green tea"])
        # A different owner's policy never covers this capture principal.
        self.generate(("writer",), personal_owner="someone-else", overwrite=True)
        self.clock.now += 400
        self.assertEqual(self.by(self.pass_())["writer"]["counts"]["held_reasons"], {"owner_not_covered_by_policy": 1})
        self.assertEqual(remote.pending(), [conflict])

    def test_forgotten_record_invalidates_its_set_and_an_outage_invalidates_nothing(self):
        self.build(profiles=("writer", "research"))
        remote = self.remotes["writer"]
        ids = [remote.remember("Paper label release one.")["id"]]
        scope = rm.load_deployment(self.base / "profiles" / "writer.json")[0]
        with rm.ScopeRuntime(scope, self.base / "state", self.env(), clock=self.clock) as runtime:
            self.assertEqual(runtime.engine.bind("ws", ids, confirm=True, request_id="b1")["status"], "bound")
        self.clock.now += 400
        self.transport.down.add(remote.port)
        outage = self.pass_()
        self.assertEqual(self.by(outage)["writer"]["outcome"], "failed")
        self.assertEqual(self.by(outage)["writer"]["reason"], "authority_unavailable")
        self.assertEqual(self.by(outage)["research"]["outcome"], "ok")  # isolation
        self.assertEqual(self.local("writer")["sets"], {"active": 1})  # an outage is not a revocation
        self.transport.down.clear()
        remote.client.forget(ids[0], expected_revision=1)
        self.clock.now += 400
        self.pass_()
        self.assertEqual(self.local("writer")["sets"], {"invalidated": 1})
        self.assertEqual(self.local("research")["sets"], {})

    def test_outage_commits_nothing_and_recovery_completes_once(self):
        self.build(profiles=("writer",))
        remote = self.remotes["writer"]
        remote.capture("t1", "Orchid shelf is green.")
        real = AuthorityClient.candidate_approve
        calls = []

        def lost(client, *args, **kwargs):
            calls.append(args[0])
            self.transport.down.add(remote.port)  # response lost after the intent was written
            return real(client, *args, **kwargs)

        with patch.object(AuthorityClient, "candidate_approve", lost):
            interrupted = self.pass_()
        self.assertEqual(self.by(interrupted)["writer"]["outcome"], "failed")
        self.assertEqual(self.local("writer")["intents"], {"open": 1, "done": 0})
        self.transport.down.clear()
        for _ in range(3):  # restarts: fresh processes' worth of state each pass
            self.clock.now += 400
            self.pass_()
        self.assertEqual(remote.memories(), ["Orchid shelf is green."])
        self.assertEqual(self.local("writer")["intents"], {"open": 0, "done": 1})
        self.assertEqual(len(calls), 1)

    def test_expired_absent_and_out_of_bounds_policy_do_nothing(self):
        self.build(profiles=("writer", "research", "notes", "archive", "reviewer"))
        for remote in self.remotes.values():
            remote.capture("t1", "Orchid shelf is green.")
        self.clock.now += 91 * 86400  # writer's window has now lapsed
        later = int(self.clock())
        self.rewrite("research", lambda s: s.pop("policy"))
        self.rewrite("notes", lambda s: s["policy"].pop("expires_at"))
        self.rewrite("archive", lambda s: s["policy"].update(expires_at=later + 91 * 86400))
        self.rewrite("reviewer", lambda s: s["policy"].update(interval_s=10, expires_at=later + 86400))
        before = len(self.transport.tools)
        result = self.pass_()
        got = {p: (r["outcome"], r["reason"]) for p, r in self.by(result).items()}
        self.assertEqual(got, {"writer": ("failed", "policy_expired"), "research": ("failed", "policy_absent"),
                               "notes": ("failed", "policy_unbounded"), "archive": ("failed", "policy_out_of_bounds"),
                               "reviewer": ("failed", "policy_out_of_bounds")})
        self.assertEqual(self.transport.tools[before:], [])  # not one authority call
        for remote in self.remotes.values():
            self.assertEqual(remote.memories(), [])
        self.assertEqual(self.local_dirs(), [])

    def local_dirs(self):
        return sorted(p.name for p in (self.base / "state").iterdir() if p.is_dir())

    def test_scope_outside_the_nine_is_refused(self):
        self.build(profiles=("writer",))
        self.remotes["writer"].capture("t1", "Orchid shelf is green.")
        table = self.table()
        table["writer"]["endpoint"] = "http://127.0.0.1:18001/mcp"
        result = self.pass_(table=table)  # synthetic endpoint is not the authorized one
        self.assertEqual(self.by(result)["writer"]["reason"], "scope_not_authorized")
        self.assertEqual(self.remotes["writer"].memories(), [])

    def test_scope_cannot_borrow_another_profiles_credentials(self):
        self.build(profiles=("reader", "writer"))
        self.rewrite("reader", lambda s: s.update(read_token_env=mo.env_names("writer")[0]))
        result = self.by(self.pass_())
        self.assertEqual(result["reader"]["reason"], "scope_not_authorized")
        self.assertEqual(result["writer"]["outcome"], "ok")

    def test_missing_protected_review_flag_fails_closed_without_candidate_calls(self):
        self.build(profiles=("writer",))
        remote = self.remotes["writer"]
        candidate = remote.capture("t1", "Synthetic personal memory.")
        original_health = AuthorityClient.health

        def missing_flag(client, *args, **kwargs):
            result = original_health(client, *args, **kwargs)
            result.pop("protected_review", None)
            return result

        self.transport.tools.clear()
        with patch.object(AuthorityClient, "health", missing_flag):
            result = self.pass_()
        row = self.by(result)["writer"]
        self.assertEqual((row["outcome"], row["reason"]), ("held", "protected_scope_refused"))
        self.assertEqual(self.transport.tools, ["memory_health"])
        self.assertEqual(remote.pending(), [candidate])
        self.assertEqual(remote.memories(), [])

    def test_authority_personal_health_explicitly_reports_review_off(self):
        self.build(profiles=("writer",))
        client = self.remotes["writer"].client
        health = client.health()
        self.assertIs(health.get("protected_review"), False)

    def test_protected_scope_and_pending_precutover_are_untouched(self):
        env = ProtectedEnvironment()
        remote = Remote(self, self.transport, 15490, namespace=env.namespace, workspace=env.workspace,
                        app=env.app, authority=env.authority, service=env.candidates)
        remote.read, remote.write = env.tokens["reader"], env.tokens["writer"]
        self.remotes["research"] = remote
        proposal = remote.client._rpc("candidate_capture", {"turn_id": "t", "content": "src",
                                                            "facts": ["Protected fact."], "request_id": "cap"},
                                      env.tokens["proposer"])
        self.generate(("research",), personal_owner="proposer")
        self.transport.tools.clear()
        result = self.pass_()
        self.assertEqual((self.by(result)["research"]["outcome"], self.by(result)["research"]["reason"]),
                         ("held", "protected_scope_refused"))
        self.assertLessEqual(set(self.transport.tools), {"memory_health"})
        self.assertNotIn("candidate_approve", self.transport.tools)
        self.assertNotIn("candidate_list", self.transport.tools)
        self.assertEqual(remote.service.inspect(proposal["candidates"][0]["id"])["status"], "pending")
        self.assertEqual(env.authority.browse(limit=25)["results"], [])
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")  # held by design, not stale

        # Pending pre-cutover request: the profile is skipped before any credential or network use.
        other = Remote(self, self.transport, 15491, namespace="demo/notes", workspace="work-notes")
        self.remotes["notes"] = other
        self.generate(("notes",), overwrite=True)
        other.capture("t1", "Orchid shelf is green.")
        pending = self.root.parent / "precutover-pending"
        pending.mkdir()
        (pending / "notes.request.json").write_text("{}")
        (pending / "solstice.json").write_text("{}")  # another name, not this profile
        self.transport.tools.clear()
        result = self.pass_(profiles=["notes"], precutover_dir=pending)
        self.assertEqual((self.by(result)["notes"]["outcome"], self.by(result)["notes"]["reason"]),
                         ("held", "precutover_pending"))
        self.assertEqual(self.transport.tools, [])
        self.assertEqual(other.memories(), [])
        (pending / "notes.request.json").unlink()
        self.assertEqual(self.pass_(profiles=["notes"], precutover_dir=pending)["status"], "ok")
        self.assertEqual(other.memories(), ["Orchid shelf is green."])

    def test_one_profiles_failures_never_stop_the_others(self):
        self.build(profiles=("editor", "writer", "research", "notes"))
        for remote in self.remotes.values():
            remote.capture("t1", "Orchid shelf is green.")
        env = self.env()
        env.pop(mo.env_names("editor")[0])                       # missing credential
        env[mo.env_names("writer")[1]] = "x" * 32               # denied write credential
        (self.base / "profiles" / "research.json").write_text("{")  # corrupt (and now world-readable)
        result = self.pass_(env=env)
        got = {p: r["outcome"] for p, r in self.by(result).items()}
        self.assertEqual(got, {"editor": "failed", "writer": "failed", "research": "failed", "notes": "ok"})
        self.assertEqual(self.by(result)["research"]["reason"], "config_invalid")
        self.assertEqual(self.by(result)["editor"]["reason"], "credential_missing")
        self.assertEqual(self.remotes["notes"].memories(), ["Orchid shelf is green."])
        for name in ("editor", "writer", "research"):
            self.assertEqual(self.remotes[name].memories(), [])
        self.assertEqual(result["status"], "degraded")

    def test_concurrent_instances_and_restarts_never_double_commit(self):
        self.build(profiles=("writer",))
        remote = self.remotes["writer"]
        ids = [remote.capture(f"t{n}", f"Orchid fact number {n}.") for n in range(4)]
        # A second instance finds the profile locked and does not touch the authority.
        import fcntl
        state = mo._private_dir(self.base / "state")
        fd = os.open(state / "writer.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = len(self.transport.tools)
        locked = self.pass_()
        self.assertEqual(self.by(locked)["writer"]["outcome"], "locked")
        self.assertEqual(self.transport.tools[before:], [])
        self.assertEqual(locked["status"], "ok")
        os.close(fd)
        # Truly concurrent instances: exactly one decides each candidate.
        barrier = threading.Barrier(4)
        results = []

        def worker():
            barrier.wait()
            results.append(self.pass_()["profiles"][0]["outcome"])

        threads = [threading.Thread(target=worker) for _ in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertIn("ok", results)
        self.assertEqual(set(results) - {"ok", "locked"}, set())
        for _ in range(3):  # restarts after the burst
            self.clock.now += 400
            self.pass_()
        self.assertEqual(sorted(remote.approved()), sorted(ids))
        self.assertEqual(remote.memories(), sorted(f"Orchid fact number {n}." for n in range(4)))
        self.assertEqual(self.local("writer")["intents"], {"open": 0, "done": 4})


class Health(Operator):
    def test_staleness_after_three_intervals_renewal_and_expiry_alert(self):
        self.build(profiles=("writer", "research"))
        self.assertEqual(self.pass_()["status"], "ok")
        interval = 300
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")
        self.clock.now += 3 * interval - 1
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")
        self.clock.now += 2
        report = mo.health(self.base, clock=self.clock)
        self.assertEqual((report["ok"], report["level"]), (False, "alert"))
        self.assertEqual([r["alerts"] for r in report["profiles"]], [["stale"], ["stale"]])
        # A tick for one profile clears only that profile's alert.
        self.pass_(profiles=["writer"])
        rows = {r["profile"]: r for r in mo.health(self.base, clock=self.clock)["profiles"]}
        self.assertEqual((rows["writer"]["level"], rows["research"]["alerts"]), ("ok", ["stale"]))
        # Renewal warns 14 days out instead of silently expiring, then expiry alerts.
        self.clock.now += 77 * 86400
        self.pass_()
        warn = mo.health(self.base, clock=self.clock)
        self.assertEqual((warn["level"], warn["profiles"][0]["warnings"]), ("warn", ["renewal_due"]))
        self.clock.now += 14 * 86400
        self.pass_()
        expired = mo.health(self.base, clock=self.clock)
        self.assertEqual(expired["level"], "alert")
        self.assertEqual(expired["profiles"][0]["alerts"], ["policy_expired", "stale"])
        # Renewal restores service.
        self.generate(("writer", "research"), overwrite=True)
        self.pass_()
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")

    def test_never_ran_failing_and_content_free_output(self):
        self.build(profiles=("writer",))
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")  # pending: just generated
        self.clock.now += 3 * 300 + 1
        os.utime(self.base / "profiles" / "writer.json", (self.clock(), self.clock()))
        self.assertEqual(mo.health(self.base, clock=self.clock)["level"], "ok")
        os.utime(self.base / "profiles" / "writer.json", (self.clock() - 1000, self.clock() - 1000))
        self.assertEqual(mo.health(self.base, clock=self.clock)["profiles"][0]["alerts"], ["never_succeeded"])
        remote = self.remotes["writer"]
        remote.capture("t1", "Private orchid is green.")
        self.transport.down.add(remote.port)
        self.pass_()
        row = mo.health(self.base, clock=self.clock)["profiles"][0]
        self.assertEqual((row["last_outcome"], row["reason"], row["consecutive_failures"]),
                         ("failed", "authority_unavailable", 1))
        self.transport.down.clear()
        self.pass_()
        text = json.dumps(mo.health(self.base, clock=self.clock))
        for private in (remote.read, remote.write, remote.endpoint, "orchid", "candidate-", "work-writer",
                        remote.namespace, WRITER, OWNER, str(self.base)):
            self.assertNotIn(private, text)
        for path in (self.base / "health").iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn("orchid", path.read_text())
        self.assertEqual(mo.health(self.base, clock=self.clock)["profiles"][0]["consecutive_failures"], 0)

    def test_cli_exit_codes_follow_the_alert_level(self):
        self.build(profiles=("writer",))
        base = ["--root", str(self.base)]

        def cli(*argv):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch("time.time", self.clock):
                return mo.main(list(argv)), out.getvalue()

        with patch.dict(os.environ, self.env()):
            self.assertEqual(cli("tick", *base, "--scopes", str(self.allowlist(self.table())))[0], 0)
        self.assertEqual(cli("health", *base)[0], 0)
        self.clock.now += 1000
        code, out = cli("health", *base)
        self.assertEqual((code, json.loads(out)["ok"]), (2, False))
        self.assertEqual(cli("status", *base)[0], 0)  # status reports; health alerts
        self.assertEqual(cli("health", "--root", str(self.base / "missing"))[0], 2)


class Units(Operator):
    def read_units(self, directory):
        return {n: (Path(directory) / n).read_text() for n in mo.UNIT_NAMES}

    def test_checked_in_units_match_the_renderer_and_are_hardened(self):
        units = mo.render_units()
        self.assertEqual(units, self.read_units(REPO / "examples/systemd/user"))
        service = units["palimpsest-cognition-maintenance.service"]
        for directive in ("UMask=0077", "NoNewPrivileges=true", "TimeoutStartSec=8min", "StartLimitBurst=10",
                          "StartLimitIntervalSec=30min", "Type=oneshot", "PrivateTmp=true",
                          "ProtectSystem=strict", "ReadWritePaths=%h/.local/state/palimpsest/maintenance",
                          "python -I -m palimpsest.domains.cognition.maintenance_operator tick"):
            self.assertIn(directive, service)
        self.assertIn("OnUnitInactiveSec=300s", units["palimpsest-cognition-maintenance.timer"])
        health = units["palimpsest-cognition-maintenance-health.service"]
        for directive in ("UMask=0077", "NoNewPrivileges=true", "TimeoutStartSec=60", "ReadOnlyPaths="):
            self.assertIn(directive, health)
        self.assertNotIn("EnvironmentFile", health)  # health never sees a credential
        for text in units.values():
            self.assertNotRegex(text, r"(?i)token=|secret=|password")
            self.assertNotIn("palimpsest-candidate-check", text)  # no ordering or conflict with it

    def test_dry_run_installer_writes_only_to_the_target(self):
        target = self.root.parent / "dry"
        sentinel = self.root.parent / "elsewhere"
        sentinel.mkdir()
        result = mo.install_dry_run(target, interval_s=600)
        self.assertEqual(result["files"], sorted(mo.UNIT_NAMES) + ["INSTALL-PLAN.txt"])
        self.assertIn("OnUnitInactiveSec=600s", (target / "systemd/user" / mo.UNIT_NAMES[1]).read_text())
        self.assertEqual(sorted(p.name for p in self.root.parent.iterdir() if p.name not in ("state",)),
                         ["dry", "elsewhere"])
        self.assertEqual(list(sentinel.iterdir()), [])
        with self.assertRaises(mo.OperatorError):
            mo.install_dry_run(target)  # no silent overwrite
        mo.install_dry_run(target, overwrite=True)
        for live in (Path.home() / ".config/systemd/user", Path("/etc/systemd/system"), Path("/usr/lib/systemd/user")):
            with self.subTest(live=live), self.assertRaises(mo.OperatorError):
                mo.install_dry_run(live)
        with self.assertRaises(mo.OperatorError):
            mo.render_units(python="/bin/py thon; rm")
        source = (REPO / "palimpsest/domains/cognition/maintenance_operator.py").read_text()
        self.assertNotIn("subprocess", source)
        self.assertNotIn("os.system", source)

    def test_custom_paths_are_rendered_without_profile_unit_dependencies(self):
        units = mo.render_units(root="/srv/demo", scopes="/etc/demo/approved.json")
        service = units[mo.UNIT_NAMES[0]]
        self.assertIn("tick --root /srv/demo --scopes /etc/demo/approved.json", service)
        self.assertNotIn("palimpsest-profile-", service)
        self.assertNotIn("--scopes", units[mo.UNIT_NAMES[2]])
        with self.assertRaises(mo.OperatorError):
            mo.render_units(scopes="/etc/demo/approved.json\nExecStart=/bin/false")

    def test_cli_install_dry_run(self):
        out, err = io.StringIO(), io.StringIO()
        self.enterContext(patch.object(Path, "home", return_value=self.root.parent / "fake-home"))
        target = self.root.parent / "cli-dry"
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(mo.main(["install-dry-run", "--target", str(target)]), 0)
            self.assertEqual(mo.main(["install-dry-run", "--target", str(Path.home() / ".config/systemd/user")]), 2)
        self.assertTrue((target / "systemd/user/palimpsest-cognition-maintenance.timer").is_file())
        self.assertFalse((Path.home() / ".config/systemd/user" / mo.UNIT_NAMES[0]).exists())


if __name__ == "__main__":
    tempfile.tempdir = None
    unittest.main()