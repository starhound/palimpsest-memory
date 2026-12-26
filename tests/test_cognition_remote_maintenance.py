"""Remote authority maintenance over the real MCP application and disposable fixtures.

Every authority here is a ``create_authority_app`` instance over in-memory OpenSearch
fixtures; the clients use the production ``AuthorityClient`` and only the final socket is
replaced by an in-process transport. No network, no live data, synthetic names only.
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.response import addinfourl

from mcp.server.fastmcp import FastMCP  # noqa: F401 - the MCP extra is required
from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import AuthorityCredentials, create_authority_app
from palimpsest import cognition as c
from palimpsest.authority_client import AuthorityClient, AuthorityClientError
from palimpsest.domains.cognition import remote_maintenance as rm
from palimpsest.domains.cognition.engine_lifecycle import (
    Engine,
    MaintenancePolicy,
    SQLiteWorkingSets,
    State,
    open_private_db,
)
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from tests.test_opensearch_authority import Embeddings
from tests.test_opensearch_protected_review import ProtectedEnvironment, SearchFixture

WRITER = "authority-writer"


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Transport:
    """The only fake: routes ``AuthorityClient`` HTTP to in-process apps by port."""

    def __init__(self):
        self.clients: dict[int, TestClient] = {}
        self.down: set[int] = set()
        self.tools: list[str] = []

    def open(self, request, timeout=None):
        port = urlsplit(request.full_url).port
        if port in self.down or port not in self.clients:
            raise URLError("down")
        body = json.loads(request.data)
        if body["method"] == "tools/call":
            self.tools.append(body["params"]["name"])
        response = self.clients[port].post(request.full_url, headers=dict(request.header_items()),
                                           content=request.data)
        headers = Message()
        headers["Content-Type"] = response.headers["content-type"]
        return addinfourl(io.BytesIO(response.content), headers, request.full_url, response.status_code)


class Remote:
    """One profile's authority: its own scope, index fixtures and credentials."""

    def __init__(self, test, transport, port, *, namespace="demo", workspace=None, app=None, authority=None,
                 service=None):
        self.port = port
        self.namespace, self.workspace = namespace, workspace or f"desk{port}"
        self.endpoint = f"http://127.0.0.1:{port}/mcp"
        self.read = f"r{port}".ljust(32, "r")
        self.write = f"w{port}".ljust(32, "w")
        if app is None:
            aggregate = OpenSearchAggregate(SearchFixture(f"cands{port}", index_uuid=f"c{port}"),
                                            self.namespace, self.workspace)
            aggregate.initialize()
            self.service = OpenSearchCandidateService(aggregate)
            self.authority = OpenSearchAuthority(SearchFixture(f"auth{port}", index_uuid=f"a{port}"),
                                                 Embeddings(), self.namespace, self.workspace)
            self.authority.initialize()
            app = create_authority_app(
                self.authority, AuthorityCredentials(self.read, self.write, self.workspace),
                candidate_service=self.service, enable_exact_revision_metadata=True)
        else:
            self.service, self.authority = service, authority
        transport.clients[port] = test.enterContext(
            TestClient(app, base_url=f"http://127.0.0.1:{port}", client=("127.0.0.1", 12345)))
        self.client = AuthorityClient(self.endpoint, self.namespace, self.workspace, self.read, self.write)

    def remember(self, text, source="user"):
        return self.client.remember(text, source, category="general")

    def capture(self, turn, fact, request_id=None):
        result = self.client._rpc("candidate_capture", {"turn_id": turn, "content": "source of " + turn,
                                                         "facts": [fact],
                                                         "request_id": request_id or "cap-" + turn},
                                  self.write)
        return result["candidates"][0]["id"]

    def pending(self):
        return [r["id"] for r in self.client.candidate_list(state="pending", limit=50)["candidates"]]

    def approved(self):
        return [r["id"] for r in self.client.candidate_list(state="approved", limit=50)["candidates"]]

    def memories(self):
        return sorted(r["content"] for r in self.client.browse(limit=25)["results"])

    def env(self):
        return {f"COG_READ_{self.port}": self.read, f"COG_WRITE_{self.port}": self.write}

    def scope(self, profile=None, **policy):
        entry = {"profile": profile or f"p{self.port}", "endpoint": self.endpoint,
                 "namespace": self.namespace, "workspace": self.workspace,
                 "read_token_env": f"COG_READ_{self.port}", "write_token_env": f"COG_WRITE_{self.port}"}
        if policy:
            entry["policy"] = {"authorized_by": "operator-one", "interval_s": 60, "max_items": 8, **policy}
        return rm.parse_deployment({"version": rm.DEPLOYMENT_VERSION, "scopes": [entry]})[0]


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "state"
        self.root.mkdir(mode=0o700)
        self.transport = Transport()
        self.enterContext(patch("palimpsest.authority_client.build_opener", lambda *a, **k: self.transport))
        self.clock = Clock()

    def remote(self, port=15301, **kwargs):
        return Remote(self, self.transport, port, **kwargs)

    def tick(self, remote_or_scope, remote=None):
        scope = remote_or_scope
        env = remote.env() if remote else None
        return rm.tick_scope(scope, self.root, env, clock=self.clock)

    def local(self, scope):
        state = State(open_private_db(self.root / scope.profile))
        try:
            return state.counts()
        finally:
            state.close()


class DeploymentFile(Base):
    def entry(self, n, **extra):
        return {"profile": f"p{n}", "endpoint": f"http://127.0.0.1:{15300 + n}/mcp", "namespace": "demo",
                "workspace": f"w{n}", "read_token_env": f"R{n}", "write_token_env": f"W{n}", **extra}

    def parse(self, *entries):
        return rm.parse_deployment({"version": rm.DEPLOYMENT_VERSION, "scopes": list(entries)})

    def test_nine_isolated_profiles_parse_and_hold_no_secret(self):
        scopes = self.parse(*[self.entry(n) for n in range(1, 10)])
        self.assertEqual(len({s.identity for s in scopes}), 9)
        self.assertTrue(all(s.policy is None for s in scopes))  # no policy: nothing runs

    def test_unsafe_or_ambiguous_files_are_refused(self):
        bad = [
            [self.entry(1, token="x" * 32)],                                   # a secret key is not a field
            [self.entry(1), self.entry(1)],                                    # duplicate profile
            [self.entry(1), {**self.entry(2), "workspace": "w1"}],            # shared namespace/workspace
            [self.entry(1), {**self.entry(2), "read_token_env": "R1"}],       # shared credential variable
            [self.entry(1), {**self.entry(2), "write_token_env": "R1"}],
            [{**self.entry(1), "write_token_env": "R1"}],                      # read == write variable
            [{**self.entry(1), "endpoint": "http://192.0.2.5:15301/mcp"}],    # not loopback
            [{**self.entry(1), "read_token_env": "lower-case"}],
            [self.entry(1, policy={"authorized_by": "op", "timeline": True})],  # no stored event time
            [self.entry(1, policy={"authorized_by": "op", "episodes": True})],
            [self.entry(1, policy={"authorized_by": "op", "approve_unique": True})],  # needs adjudicate+owner
            [self.entry(1, policy={"authorized_by": "op", "unknown": True})],
            [{**{k: v for k, v in self.entry(1).items() if k != "write_token_env"},
              "policy": {"authorized_by": "op", "adjudicate": True}}],         # review needs the write variable
        ]
        for scopes in bad:
            with self.subTest(scopes=scopes), self.assertRaises(rm.DeploymentError):
                self.parse(*scopes)
        with self.assertRaises(rm.DeploymentError):
            rm.parse_deployment({"version": "other", "scopes": [self.entry(1)]})

    def test_file_must_be_private_and_not_a_link(self):
        path = self.root.parent / "deployment.json"
        path.write_text(json.dumps({"version": rm.DEPLOYMENT_VERSION, "scopes": [self.entry(1)]}))
        os.chmod(path, 0o644)
        with self.assertRaises(rm.DeploymentError):
            rm.load_deployment(path)
        os.chmod(path, 0o600)
        self.assertEqual(rm.load_deployment(path)[0].profile, "p1")
        link = self.root.parent / "link.json"
        link.symlink_to(path)
        with self.assertRaises(OSError):
            rm.load_deployment(link)


class CandidateReview(Base):
    def test_candidate_scan_finds_exact_peer_beyond_one_hundred(self):
        remote = self.remote()
        for n in range(101):
            remote.capture(f"unrelated-{n}", f"Unrelated candidate fact {n}.")
        duplicates = {remote.capture(f"repeat-{n}", "Orchid shelf is green.") for n in range(110)}
        target = remote.capture("target", "Orchid shelf is green.")
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        state = State(open_private_db(self.root / "direct"))
        self.addCleanup(state.close)
        ids = []
        cursor = None
        while True:
            page = client.candidate_list(state="pending", limit=50, after=cursor)
            ids.extend(item["id"] for item in page["candidates"])
            cursor = page["next_after"]
            if cursor is None:
                break
        peer_ids = [ident for ident in ids if ident != target]
        self.assertTrue(set(peer_ids[100:]) & duplicates)
        report = rm.RemoteAdjudicator(client, state).evaluate(target)
        self.assertEqual(report["recommendation"], "duplicate_of_candidate")
        self.assertIn(report["duplicate_of"], duplicates)
        self.assertGreater(report["scan"]["candidates"], 100)
        self.assertFalse(report["scan"]["truncated"])

    def test_candidate_conflict_on_later_page_holds_for_manual_review(self):
        remote = self.remote()
        conflicts = {remote.capture(f"conflict-{n}", "I don't like green tea") for n in range(110)}
        target = remote.capture("target", "I like green tea")
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        state = State(open_private_db(self.root / "conflict"))
        self.addCleanup(state.close)
        ids = []
        cursor = None
        while True:
            page = client.candidate_list(state="pending", limit=50, after=cursor)
            ids.extend(item["id"] for item in page["candidates"])
            cursor = page["next_after"]
            if cursor is None:
                break
        peer_ids = [ident for ident in ids if ident != target]
        self.assertTrue(set(peer_ids[100:]) & conflicts)
        report = rm.RemoteAdjudicator(client, state).evaluate(target)
        self.assertEqual(report["recommendation"], "conflict_hold")
        self.assertIn(report["conflicts"][0]["id"], conflicts)

    def test_candidate_nonterminal_cursor_must_equal_last_listed_id(self):
        remote = self.remote()
        for n in range(55):
            remote.capture(f"cursor-{n}", f"Unrelated cursor fact {n}.")
        target = remote.capture("target", "Orchid shelf is green.")
        state = State(open_private_db(self.root / "bad-cursor"))
        self.addCleanup(state.close)
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        original = client.candidate_list
        def malformed(*args, **kwargs):
            page = original(*args, **kwargs)
            if page["candidates"] and page["next_after"] is not None:
                page = {**page, "next_after": page["next_after"] + "-skipped"}
            return page
        with patch.object(client, "candidate_list", side_effect=malformed):
            with self.assertRaises(AuthorityClientError):
                rm.RemoteAdjudicator(client, state).evaluate(target)

    def test_candidate_page_metadata_must_match_inspected_evidence(self):
        remote = self.remote()
        remote.capture("peer", "Unrelated peer fact.")
        target = remote.capture("target", "Orchid shelf is green.")
        state = State(open_private_db(self.root / "stale-evidence"))
        self.addCleanup(state.close)
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        original = client.candidate_inspect
        def stale(candidate_id):
            row = original(candidate_id)
            if candidate_id != target:
                row = {**row, "confirmation_sha256": "0" * 64}
            return row
        with patch.object(client, "candidate_inspect", side_effect=stale):
            with self.assertRaises(AuthorityClientError):
                rm.RemoteAdjudicator(client, state).evaluate(target)

    def test_incomplete_scan_cannot_act_on_early_duplicate(self):
        remote = self.remote()
        duplicate = remote.capture("early", "Orchid shelf is green.")
        target = remote.capture("target", "Orchid shelf is green.")
        state = State(open_private_db(self.root / "limited-duplicate"))
        self.addCleanup(state.close)
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        policy = rm.PersonalPolicy(authorized_by="operator", personal_owner=WRITER,
                                   consolidate_duplicates=True)
        adjudicator = rm.RemoteAdjudicator(client, state, scan_limit=1)
        with patch.object(adjudicator, "_scans", return_value=(
                ([{"kind": "candidate", "id": duplicate, "canonical": True}], [], 1, True),
                ([], [{"kind": "memory", "id": "late-conflict"}], 1, False))):
            report = adjudicator.evaluate(target)
            self.assertEqual(report["recommendation"], "scan_incomplete")
            result = adjudicator.adjudicate(target, policy)
        self.assertEqual(result["status"], "held")
        self.assertIsNone(state.intent(target))
        self.assertIn(target, remote.pending())
        self.assertIn(duplicate, remote.pending())

    def test_candidate_stream_fails_closed_when_page_is_interrupted(self):
        remote = self.remote()
        target = remote.capture("target", "Orchid shelf is green.")
        state = State(open_private_db(self.root / "interrupt"))
        self.addCleanup(state.close)
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        original = client.candidate_list
        calls = 0
        def interrupted(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise AuthorityClientError("interrupted synthetic page")
            return original(*args, **kwargs)
        with patch.object(client, "candidate_list", side_effect=interrupted):
            with self.assertRaises(AuthorityClientError):
                rm.RemoteAdjudicator(client, state).evaluate(target)

    def test_explicit_scan_limit_holds_instead_of_deciding_on_truncation(self):
        remote = self.remote()
        for n in range(3):
            remote.capture(f"unrelated-{n}", f"Unrelated candidate fact {n}.")
        target = remote.capture("target", "Orchid shelf is green.")
        state = State(open_private_db(self.root / "limited"))
        self.addCleanup(state.close)
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        report = rm.RemoteAdjudicator(client, state, scan_limit=2).evaluate(target)
        self.assertEqual(report["recommendation"], "scan_incomplete")
        self.assertTrue(report["scan"]["truncated"])

    def test_review_finds_duplicate_after_425_active_memories(self):
        remote = self.remote()
        for n in range(425):
            remote.remember(f"Unrelated memory item {n}.")
        remote.remember("Orchid shelf is green.")
        cid = remote.capture("t1", "Orchid shelf is green.")
        client = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace,
                                 remote.read, remote.write)
        state = State(open_private_db(self.root / "direct"))
        self.addCleanup(state.close)
        report = rm.RemoteAdjudicator(client, state).evaluate(cid)
        self.assertEqual(report["recommendation"], "duplicate_of_memory")

    def test_default_review_is_nonpromoting_and_the_ledger_prevents_rereview(self):
        remote = self.remote()
        cid = remote.capture("t1", "Orchid shelf is green.")
        scope = remote.scope(adjudicate=True)
        first = self.tick(scope, remote)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(first["adjudicate"], {"evaluated": 1})
        self.assertEqual(remote.pending(), [cid])  # captured, reviewed, never approved
        self.assertEqual(remote.memories(), [])
        self.assertEqual(self.local(scope)["reviews"], {"unique": 1})
        self.assertEqual(self.local(scope)["intents"], {"open": 0, "done": 0})
        # Within the ledger window an unchanged candidate is not reviewed again, across restarts.
        self.clock.now += 61
        self.assertEqual(self.tick(scope, remote)["adjudicate"], {})
        self.clock.now += rm.DEFAULT_REVIEW_TTL_S
        self.assertEqual(self.tick(scope, remote)["adjudicate"], {"evaluated": 1})
        self.assertNotIn("candidate_approve", self.transport.tools)
        self.assertNotIn("candidate_reject", self.transport.tools)

    def test_dedicated_pair_can_adjudicate_and_recheck_but_cannot_capture_or_edit(self):
        pair = {"maintenance_read_token": "q" * 42, "maintenance_write_token": "z" * 42}
        from palimpsest.authority_client import AuthorityClientError
        factory = AuthorityCredentials
        with patch(__name__ + ".AuthorityCredentials", side_effect=lambda *a: factory(*a, **pair)):
            remote = self.remote()
        ident = remote.capture("scoped-one", "Pots on the terrace are blue.")
        scope = remote.scope(adjudicate=True, approve_unique=True, recheck=True, personal_owner=WRITER)
        env = dict(zip(remote.env(), pair.values(), strict=True))
        report = rm.tick_scope(scope, self.root, env, clock=self.clock)
        self.assertEqual(report["adjudicate"], {"adjudicated": 1})
        self.assertEqual(remote.approved(), [ident])
        mid = remote.authority.request_ident("candidate-promotion:" + ident)
        with rm.ScopeRuntime(scope, self.root, env, clock=self.clock) as runtime:
            assert runtime.engine is not None
            self.assertEqual(runtime.engine.bind("ws", [mid], confirm=True, request_id="bind-ws")["status"], "bound")
        self.clock.now += 61
        self.assertEqual(rm.tick_scope(scope, self.root, env, clock=self.clock)["recheck"], {"ok": 1})
        duplicate = remote.capture("duplicate", "Pots on the terrace are blue.")
        self.clock.now += 61
        merge = remote.scope(adjudicate=True, consolidate_duplicates=True, personal_owner=WRITER)
        rm.tick_scope(merge, self.root, env, clock=self.clock)
        self.assertNotIn(duplicate, remote.pending())
        self.assertEqual(remote.memories(), ["Pots on the terrace are blue."])
        remote.write = pair["maintenance_write_token"]
        with self.assertRaises(AuthorityClientError):
            remote.capture("scoped-two", "Untrusted upload.")
        limited = AuthorityClient(remote.endpoint, remote.namespace, remote.workspace, *pair.values())
        with self.assertRaises(AuthorityClientError):
            limited.remember("Unreviewed input.", "user", category="general")
        self.assertEqual(remote.pending(), [])

    def test_personal_commit_is_gated_and_keeps_the_vector_computed_at_commit(self):
        remote = self.remote()
        mine = remote.capture("t1", "Orchid shelf is green.")
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner=WRITER)
        report = self.tick(scope, remote)
        self.assertEqual(report["adjudicate"], {"adjudicated": 1})
        self.assertEqual(remote.pending(), [])
        self.assertEqual(remote.approved(), [mine])
        self.assertEqual(remote.memories(), ["Orchid shelf is green."])
        memory_id = remote.authority.request_ident("candidate-promotion:" + mine)
        stored = remote.authority._read(memory_id)["_source"]
        self.assertEqual(stored["content"], "Orchid shelf is green.")
        self.assertEqual(len(stored["vector"]), remote.authority.backend.dimension)
        state = State(open_private_db(self.root / scope.profile))
        self.addCleanup(state.close)
        outcome = json.loads(state.intent(mine)["outcome"])
        self.assertEqual(outcome["authority_memory_id"], memory_id)
        self.assertTrue(outcome["vector"]["computed_at_commit"])
        self.assertEqual(outcome["vector"]["model"], stored["model"])
        # A later pass replays nothing: one memory, intent complete.
        self.clock.now += 120
        self.tick(scope, remote)
        self.assertEqual(remote.memories(), ["Orchid shelf is green."])
        self.assertEqual(self.local(scope)["intents"], {"open": 0, "done": 1})

    def test_each_commit_switch_is_separate_and_owner_scoped(self):
        remote = self.remote()
        remote.remember("Reading lamp is brass.")
        dup = remote.capture("t1", "Reading lamp is brass.")
        fresh = remote.capture("t2", "Tea cup is blue.")
        # Consolidation alone never approves a unique candidate.
        only_dups = remote.scope("dups", adjudicate=True, consolidate_duplicates=True, personal_owner=WRITER)
        report = self.tick(only_dups, remote)
        self.assertEqual(report["adjudicate"], {"adjudicated": 1, "held": 1})
        self.assertEqual(remote.pending(), [fresh])
        self.assertEqual(remote.memories(), ["Reading lamp is brass."])  # the repeat was not promoted
        rejected = remote.client.candidate_list(state="rejected", limit=50)["candidates"]
        self.assertEqual([r["id"] for r in rejected], [dup])
        # Another owner is not covered by the policy.
        other = remote.scope("other", adjudicate=True, approve_unique=True, personal_owner="someone-else")
        self.assertEqual(self.tick(other, remote)["held_reasons"], {"owner_not_covered_by_policy": 1})
        self.assertEqual(remote.pending(), [fresh])
        self.assertEqual(remote.memories(), ["Reading lamp is brass."])

    def test_conflicts_and_unverified_provenance_are_held_for_a_human(self):
        remote = self.remote()
        remote.remember("I like green tea")
        conflict = remote.capture("t1", "I don't like green tea")
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner=WRITER)
        report = self.tick(scope, remote)
        self.assertEqual(report["held_reasons"], {"no_authorized_action": 1})
        self.assertEqual(remote.pending(), [conflict])
        # Break the stored source turn: provenance no longer verifies, so nothing is committed.
        orphan = remote.capture("t2", "Window latch is loose.")
        row = remote.service.aggregates.get(orphan)
        turn = remote.service.aggregates.backend.documents[
            remote.service.aggregates._doc_id(row["payload"]["turn_aggregate_id"])]
        turn["_source"]["payload"]["content"] = "tampered"
        self.clock.now += 61
        self.tick(scope, remote)
        self.assertIn(orphan, remote.pending())
        self.assertEqual(remote.memories(), ["I like green tea"])

    def test_denied_credentials_and_outage_commit_nothing(self):
        remote = self.remote()
        cid = remote.capture("t1", "Orchid shelf is green.")
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner=WRITER)
        # A read-only credential in the write slot is refused by the authority.
        env = {**remote.env(), f"COG_WRITE_{remote.port}": "x" * 32}
        denied = rm.tick_scope(scope, self.root, env, clock=self.clock)
        self.assertEqual(denied["adjudicate"], {"error:AuthorityClientError": 1})
        self.assertEqual(remote.pending(), [cid])
        # No write credential at all: rechecks still run, review reports the gap.
        env = {k: v for k, v in remote.env().items() if k.startswith("COG_READ")}
        missing = rm.tick_scope(scope, self.root, env, clock=self.clock)
        self.assertEqual((missing["status"], missing["adjudicate"]), ("degraded", {"credential_missing": 1}))
        # Outage: unavailable, nothing decided, nothing recorded as reviewed.
        self.transport.down.add(remote.port)
        outage = self.tick(scope, remote)
        self.assertEqual(outage["status"], "ok")
        self.assertEqual(outage["adjudicate"], {"error:AuthorityClientError": 1})
        self.assertEqual(self.local(scope)["reviews"], {})
        self.transport.down.clear()
        self.assertEqual(remote.pending(), [cid])
        self.assertEqual(remote.memories(), [])

    def test_revoked_capture_consent_blocks_the_commit(self):
        remote = self.remote()
        cid = remote.capture("t1", "Orchid shelf is green.")
        remote.client.capture_consent_set(state="revoked", denied_categories=[], retention="durable",
                                          existing_history="retain", source="synthetic", expected_version=0)
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner=WRITER)
        report = self.tick(scope, remote)
        self.assertEqual(report["held_reasons"], {"refused_by_authority": 1})
        self.assertEqual(remote.pending(), [cid])
        self.assertEqual(remote.memories(), [])
        self.assertEqual(self.local(scope)["intents"], {"open": 1, "done": 0})  # visible to the operator

    def test_interrupted_commit_resumes_once_after_restart_and_outage(self):
        remote = self.remote()
        ids = [remote.capture(f"t{n}", f"Orchid fact number {n}.") for n in range(3)]
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner=WRITER, max_items=1)
        real = AuthorityClient.candidate_approve
        calls = []

        def drop(client, *args, **kwargs):
            calls.append(args[0])
            self.transport.down.add(remote.port)  # the response is lost after intent was written
            return real(client, *args, **kwargs)

        with patch.object(AuthorityClient, "candidate_approve", drop):
            interrupted = self.tick(scope, remote)
        self.assertEqual(interrupted["adjudicate"], {"error:AuthorityClientError": 1})
        self.assertEqual(self.local(scope)["intents"], {"open": 1, "done": 0})
        self.transport.down.clear()
        # Fresh process state each tick: the cursor and intent are durable per scope.
        for _ in range(4):
            self.clock.now += 1
            self.tick(scope, remote)
        self.assertEqual(sorted(remote.approved()), sorted(ids))
        self.assertEqual(remote.memories(), [f"Orchid fact number {n}." for n in range(3)])
        self.assertEqual(self.local(scope)["intents"], {"open": 0, "done": 3})

    def test_protected_review_is_never_touched_by_maintenance(self):
        env = ProtectedEnvironment()
        transport = self.transport
        namespace, workspace = env.namespace, env.workspace
        remote = Remote(self, transport, 15390, namespace=namespace, workspace=workspace, app=env.app,
                        authority=env.authority, service=env.candidates)
        remote.read, remote.write = env.tokens["reader"], env.tokens["writer"]
        remote.client = AuthorityClient(remote.endpoint, namespace, workspace, remote.read, remote.write)
        proposal = env.tokens["proposer"]
        before = remote.client._rpc("candidate_capture", {"turn_id": "t", "content": "src", "facts": ["Protected fact."],
                                                            "request_id": "cap"}, proposal)
        scope = remote.scope(adjudicate=True, approve_unique=True, personal_owner="proposer")
        report = rm.tick_scope(scope, self.root, remote.env(), clock=self.clock)
        self.assertEqual(report["held_reasons"], {"protected_review": 1})
        self.assertNotIn("candidate_approve", self.transport.tools)
        self.assertEqual(remote.service.inspect(before["candidates"][0]["id"])["status"], "pending")
        self.assertEqual(env.authority.browse(limit=25)["results"], [])


class WorkingSetLifecycle(Base):
    def bound(self, remote, scope, texts):
        ids = [remote.remember(t)["id"] for t in texts]
        with rm.ScopeRuntime(scope, self.root, remote.env(), clock=self.clock) as runtime:
            bound = runtime.engine.bind("ws", ids, confirm=True, request_id="bind-ws")
        self.assertEqual(bound["status"], "bound")
        return ids

    def test_correction_forget_and_replay_invalidate_on_maintenance_ticks(self):
        remote = self.remote()
        scope = remote.scope(recheck=True, practice=True)
        ids = self.bound(remote, scope, ["Paper label release one.", "Paper label release two."])
        self.assertEqual(self.tick(scope, remote)["recheck"], {})  # not due yet
        self.clock.now += 61
        self.assertEqual(self.tick(scope, remote)["recheck"], {"ok": 1})
        # Replay is a no-op for the same request id; the set is not re-pinned or duplicated.
        with rm.ScopeRuntime(scope, self.root, remote.env(), clock=self.clock) as runtime:
            replay = runtime.engine.bind("ws", ids, confirm=True, request_id="bind-ws")
            self.assertEqual(replay["status"], "bound")
            with self.assertRaises(rm.WorkingSetConflict):
                runtime.engine.bind("ws", ids, confirm=True, request_id="another")
        self.assertEqual(self.local(scope)["sets"], {"active": 1})
        # A correction elsewhere in the authority changes the pinned revision.
        revision = remote.client.inspect(ids[0])["revision"]
        remote.client.correct(ids[0], "Paper label release one revised.", "user", expected_revision=revision)
        self.clock.now += 61
        self.assertEqual(self.tick(scope, remote)["recheck"], {"invalidated": 1})
        self.assertEqual(self.local(scope)["sets"], {"invalidated": 1})
        with rm.ScopeRuntime(scope, self.root, remote.env(), clock=self.clock) as runtime:
            self.assertEqual(runtime.engine.output("ws")["status"], "invalidated")  # never re-pinned

    def test_inspect_only_outage_is_not_evidence_of_forget(self):
        remote = self.remote()
        scope = remote.scope(recheck=True, practice=True)
        self.bound(remote, scope, ["Paper label release one."])
        self.clock.now += 61
        with patch.object(AuthorityClient, 'inspect', side_effect=c.AuthorityClientError('backend unavailable')):
            down = self.tick(scope, remote)
        self.assertEqual(self.local(scope)['sets'], {'active': 1})
        self.assertEqual(down['recheck'], {'unavailable': 1})
        original = AuthorityClient.call

        def outage(client, tool, arguments):
            if tool == 'memory_inspect':
                raise c.AuthorityClientError('unavailable')
            return original(client, tool, arguments)

        self.clock.now += 3600
        with patch.object(AuthorityClient, 'call', outage):
            self.assertEqual(self.tick(scope, remote)['recheck'], {'unavailable': 1})
        self.assertEqual(self.local(scope)['sets'], {'active': 1})

    def test_forget_invalidates_and_outage_never_does(self):
        remote = self.remote()
        scope = remote.scope(recheck=True, practice=True)
        ids = self.bound(remote, scope, ["Paper label release one."])
        self.transport.down.add(remote.port)
        self.clock.now += 61
        down = self.tick(scope, remote)
        self.assertEqual((down["status"], down["recheck_status"]), ("ok", "unavailable"))
        self.assertEqual(self.local(scope)["sets"], {"active": 1})  # an outage is not a revocation
        self.transport.down.clear()
        remote.client.forget(ids[0], expected_revision=1)
        self.clock.now += 3600
        self.assertEqual(self.tick(scope, remote)["recheck"], {"invalidated": 1})
        with rm.ScopeRuntime(scope, self.root, remote.env(), clock=self.clock) as runtime:
            self.assertEqual(runtime.engine.output("ws")["status"], "invalidated")

    def test_ticks_never_enroll_and_remote_times_are_never_synthesized(self):
        remote = self.remote()
        remote.remember("Paper label release one.")
        scope = remote.scope(recheck=True, adjudicate=True)
        self.assertEqual(self.tick(scope, remote)["recheck"], {})
        self.assertEqual(self.local(scope)["sets"], {})
        # Even an engine built by hand with every time-ordered stage on derives none from an
        # authority record: its valid_from is the authority's own write instant.
        ids = [remote.client.browse(limit=25)["results"][0]["id"]]
        state = State(open_private_db(self.root / "manual"))
        self.addCleanup(state.close)
        from palimpsest.domains.cognition.materialization import Materializer
        engine = Engine(c.Authority(remote.endpoint, remote.namespace, remote.workspace, remote.read,
                                    exact_bridge=True), SQLiteWorkingSets(state), state,
                        policy=MaintenancePolicy("operator-one", timeline=True, episodes=True, interval_s=60),
                        materializer=Materializer(self.root / "manual"), clock=self.clock)
        engine.bind("m", ids, confirm=True, request_id="r-m")
        report = engine.tick()["materialize"][0]
        self.assertEqual(report["status"], "ok")
        self.assertEqual({r["reason"] for r in report["skipped"]}, {"skipped:no_stored_time"})
        self.assertEqual({r["stage"] for r in report["skipped"]}, {"timeline", "event"})


class NineProfiles(Base):
    def test_nine_scopes_are_isolated_degrade_independently_and_report_sanitized_status(self):
        remotes = [self.remote(15310 + n) for n in range(9)]
        secrets = [r.read for r in remotes] + [r.write for r in remotes]
        env = {k: v for r in remotes for k, v in r.env().items()}
        entries = [r.scope(f"profile{n}", adjudicate=True, approve_unique=True,
                           personal_owner=WRITER, recheck=True) for n, r in enumerate(remotes)]
        for n, r in enumerate(remotes):
            r.capture("t1", f"Private orchid {n} is green.")
        self.transport.down.add(remotes[3].port)         # outage in one profile
        env.pop(f"COG_READ_{remotes[5].port}")           # missing credential in another
        env[f"COG_WRITE_{remotes[6].port}"] = "x" * 32    # denied write credential in a third
        result = rm.tick_all(entries, self.root, env, clock=self.clock)
        by = {s["profile"]: s for s in result["scopes"]}
        self.assertEqual(result["status"], "degraded")
        for n in (0, 1, 2, 4, 7, 8):
            self.assertEqual(by[f"profile{n}"]["adjudicate"], {"adjudicated": 1}, n)
            self.assertEqual(remotes[n].memories(), [f"Private orchid {n} is green."])
        self.assertEqual(by["profile3"]["adjudicate"], {"error:AuthorityClientError": 1})
        self.assertEqual((by["profile5"]["status"], by["profile5"]["reason"]), ("unavailable", "credential_missing"))
        self.assertEqual(by["profile6"]["adjudicate"], {"error:AuthorityClientError": 1})
        for n in (5, 6):
            self.assertEqual(remotes[n].memories(), [])
        # State is per profile; a state directory cannot be reused for another scope.
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         sorted(f"profile{n}" for n in range(9) if n != 5) + [])
        stolen = rm.ScopeConfig(**{**entries[1].__dict__, "profile": "profile0"})
        self.assertEqual(rm.tick_scope(stolen, self.root, env, clock=self.clock)["reason"], "state_scope_mismatch")
        status = json.dumps([rm.scope_status(s, self.root, env, probe=True, clock=self.clock) for s in entries])
        for secret in secrets + [r.endpoint for r in remotes] + ["orchid", "candidate-", "memory", "demo", "desk"]:
            self.assertNotIn(secret, status)
        parsed = json.loads(status)
        self.assertEqual(parsed[0]["local"]["intents"], {"open": 0, "done": 1})
        self.assertEqual(parsed[0]["authority"], {"reachable": True, "protected_review": False,
                                                   "write_credential": "accepted"})
        self.assertEqual(parsed[3]["authority"]["reachable"], False)
        self.assertEqual(parsed[5]["credentials"], {"read": False, "write": True})
        self.assertEqual(parsed[6]["authority"]["write_credential"], "refused_or_unavailable")
        # Recovery: the next pass completes what the outage skipped, without repeating any commit.
        self.transport.down.clear()
        self.assertEqual(remotes[3].memories(), [])  # the outage committed nothing
        env = {k: v for r in remotes for k, v in r.env().items()}
        self.clock.now += 61
        again = rm.tick_all(entries, self.root, env, clock=self.clock)
        self.assertEqual(again["status"], "ok")
        for n, r in enumerate(remotes):
            self.assertEqual(r.memories(), [f"Private orchid {n} is green."])


class Command(Base):
    def run_cli(self, *argv, stdin=b""):
        out, err = io.StringIO(), io.StringIO()
        stdin_stream = type("S", (), {"buffer": io.BytesIO(stdin)})()
        with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", stdin_stream):
            code = rm.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_validate_status_tick_bind_and_forget_commands(self):
        remote = self.remote()
        remote.capture("t1", "Orchid shelf is green.")
        ids = [remote.remember("Paper label release one.")["id"]]
        deployment = self.root.parent / "deployment.json"
        scope = {"profile": "work", "endpoint": remote.endpoint, "namespace": remote.namespace,
                 "workspace": remote.workspace, "read_token_env": "COG_R", "write_token_env": "COG_W",
                 "policy": {"authorized_by": "operator-one", "recheck": True, "adjudicate": True,
                            "interval_s": 60}}
        deployment.write_text(json.dumps({"version": rm.DEPLOYMENT_VERSION, "scopes": [scope]}))
        os.chmod(deployment, 0o600)
        state = str(self.root.parent / "cli-state")
        base = ["--deployment", str(deployment), "--state-root", state]
        with patch.dict(os.environ, {"COG_R": remote.read, "COG_W": remote.write}):
            code, out, _ = self.run_cli("validate", *base)
            self.assertEqual((code, json.loads(out)), (0, {"status": "ok", "profiles": ["work"]}))
            code, out, err = self.run_cli("bind", *base, "--profile", "work",
                                          stdin=json.dumps({"set_id": "ws", "ids": ids, "request_id": "r1"}).encode())
            self.assertEqual(code, 2)  # no --confirm: nothing is pinned
            self.assertNotIn("ws", err)
            code, out, _ = self.run_cli("bind", *base, "--profile", "work", "--confirm",
                                        stdin=json.dumps({"set_id": "ws", "ids": ids, "request_id": "r1"}).encode())
            self.assertEqual((code, json.loads(out)), (0, {"status": "bound", "pins": 1}))
            code, out, _ = self.run_cli("tick", *base)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["scopes"][0]["adjudicate"], {"evaluated": 1})
            self.assertEqual(remote.memories(), ["Paper label release one."])
            code, out, _ = self.run_cli("status", *base, "--probe")
            status = json.loads(out)["scopes"][0]
            self.assertEqual(status["local"]["sets"], {"active": 1})
            self.assertEqual(status["authority"]["reachable"], True)
            self.assertNotIn(remote.read, out)
            self.assertNotIn(remote.endpoint, out)
            code, out, _ = self.run_cli("forget", *base, "--profile", "work", "--confirm",
                                        stdin=json.dumps({"set_id": "ws", "request_id": "f1"}).encode())
            self.assertEqual((code, json.loads(out)["status"]), (0, "forgotten"))
            self.transport.down.add(remote.port)
            code, out, _ = self.run_cli("tick", *base)
            self.assertEqual((code, json.loads(out)["status"]), (0, "ok"))  # an outage is reported, not fatal
            code, _, err = self.run_cli("status", "--deployment", str(deployment), "--state-root", state,
                                        "--profile", "missing")
            self.assertEqual(code, 2)
            self.assertNotIn(str(deployment), err)


if __name__ == "__main__":
    unittest.main()
