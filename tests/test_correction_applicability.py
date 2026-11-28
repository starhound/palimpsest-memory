import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts.operations import ContractPermissionError, IdempotencyConflict, UnsupportedArgument
from palimpsest.identity import Identity
from palimpsest.retrieval import support_decision
from palimpsest.service import Service
from palimpsest.store import Store
from tests.retention_fixtures import remember_verified
from tests.test_temporal_expiry_parity import PalimpsestProvider, TOOLS, cli_main


def assert_revision_bound(store, row, principal=None):
    """Guard: a correction successor is eligible because Store.correct bound it.

    No fixture repair happens here. Store.correct must attest the successor
    itself (provenance_ref names the correction event, provenance_hash is the
    sha256 of the NEW content, never the parent's evidence hash); repairing it
    from a test would mask that product contract. Replays return the same row.
    """
    inspected = store.provenance_inspect(row["id"], principal=principal)
    assert inspected["classification"] == "verified", inspected
    assert inspected["eligible"], inspected
    persisted = store.inspect(row["id"], principal=principal)
    assert persisted["provenance_hash"] == hashlib.sha256(row["content"].encode()).hexdigest(), persisted
    assert persisted["provenance_ref"] == "correction-event:" + row["correction_event_id"], persisted
    return row


class CorrectionApplicabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {"PALIMPSEST_EMBEDDING_ENABLED": "0",
                                     "PALIMPSEST_MEMORY_BACKEND": "deterministic", "LANGFUSE_ENABLED": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.path = Path(self.tmp.name) / "memory.sqlite3"
        self.store = Store(self.path, namespace="n", workspace="w")
        self.service = Service(self.store, require_principal=True)
        self.actor = Identity("reviewer", "deploy", "w")
        self.old = remember_verified(self.store, "Project timeout is 30 seconds", "user:original",
                                     t_valid="2026-01-01T00:00:00Z")

    def correct(self, fact=None, **changes):
        args = dict(id=(fact or self.old)["id"], content="Project timeout is 45 seconds",
                    source="user:evidence", t_valid="2026-01-10T00:00:00Z")
        args.update(changes)
        return self.bound(self.service.dispatch("correct", args, principal=self.actor))

    def bound(self, row):
        return assert_revision_bound(self.store, row, principal=self.actor)

    def results(self, query="Project timeout", **kwargs):
        return [self.service.dispatch(op, dict(query=query, **kwargs), principal=self.actor)["results"]
                for op in ("search", "search_hybrid", "embedding_search")]

    def assert_ids(self, expected, **kwargs):
        for rows in self.results(**kwargs):
            self.assertEqual([r["id"] for r in rows], expected)

    def test_multihop_equal_clock_lineage_hashes_and_boundaries(self):
        with patch.object(self.store, "_now", return_value="2026-02-01T00:00:00Z"):
            second = self.correct(request_id="edge-1")
            third = self.correct(second, content="Project timeout is 60 seconds",
                                 t_valid="2026-01-20T02:00:00+0200", request_id="edge-2")
        for instant, expected in (("2025-12-31T23:59:59Z", []),
                                  ("2026-01-01T00:00:00Z", [self.old["id"]]),
                                  ("2026-01-09T23:59:59Z", [self.old["id"]]),
                                  ("2026-01-10T00:00:00Z", [second["id"]]),
                                  ("2026-01-20T00:00:00Z", [third["id"]])):
            self.assert_ids(expected, as_of=instant)
        self.assert_ids([third["id"]])
        for fact in (self.old, second, third):
            report = self.store.correction_history(fact["id"], principal=self.actor)
            self.assertEqual(report["event_count"], 2)
            self.assertEqual([e["old_fact_id"] for e in report["events"]], [self.old["id"], second["id"]])
            self.assertEqual([e["new_fact_id"] for e in report["events"]], [second["id"], third["id"]])
            for event, before, after in zip(report["events"], (self.old, second), (second, third)):
                self.assertEqual(event["old_content_sha256"], hashlib.sha256(before["content"].encode()).hexdigest())
                self.assertEqual(event["new_content_sha256"], hashlib.sha256(after["content"].encode()).hexdigest())
                self.assertEqual(event["source_ref"], after["source"])
                self.assertEqual(event["old_source"], before["source"])
                self.assertEqual(event["effective_at"], after["t_valid"])
                self.assertEqual(event["actor"], "reviewer:deploy")
        bounded = self.store.correction_history(third["id"], limit=1)
        self.assertEqual((len(bounded["events"]), bounded["event_count"], bounded["truncated"]), (1, 2, True))
        for limit in (0, 501, True, "2"):
            with self.assertRaises(ValueError):
                self.store.correction_history(third["id"], limit=limit)

    def test_scheduled_correction_keeps_predecessor_current_until_effective_time(self):
        new = self.correct(t_valid="2999-01-01T00:00:00Z")
        for instant, expected in (("2998-12-31T23:59:59Z", self.old), ("2999-01-01T00:00:00Z", new)):
            with patch.object(self.store, "_now", return_value=instant):
                self.assert_ids([expected["id"]])
        self.assert_ids([self.old["id"]], as_of="2026-01-05T00:00:00Z")

    def test_same_effective_instant_selects_only_last_leaf(self):
        second = self.correct()
        third = self.correct(second, content="Project timeout is 60 seconds")
        self.assert_ids([self.old["id"]], as_of="2026-01-09T23:59:59Z")
        self.assert_ids([third["id"]], as_of="2026-01-10T00:00:00Z")
        self.assert_ids([third["id"]])

    def test_rejects_branching_reverse_time_and_permanent_resurrection(self):
        with self.assertRaises(ValueError):
            self.correct(t_valid="2025-12-31T23:59:59Z")
        new = self.correct()
        with self.assertRaises(ValueError):
            self.correct(content="Project timeout is 99 seconds")
        self.store.forget(new["id"])
        with self.assertRaises(ValueError):
            self.correct(new)
        for category in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative"):
            fact = self.store.remember("Project timeout excluded", "fixture", category=category,
                                       t_valid="2026-01-01T00:00:00Z")
            with self.assertRaises(ValueError):
                self.correct(fact)
        self.assertEqual(self.store.correction_history(self.old["id"])["event_count"], 1)
        self.assert_ids([])

    def test_historical_revision_still_requires_all_support_and_temporal_gates(self):
        self.correct()
        self.assert_ids([self.old["id"]], as_of="2026-01-05T00:00:00Z")
        with self.store._connection() as db:
            original = dict(db.execute("SELECT * FROM memories WHERE id=?", (self.old["id"],)).fetchone())
        mutations = ({"status": "deleted"}, {"status": "tombstoned"}, {"status": "expired"},
                     {"superseded_by": None}, {"provenance_complete": 0}, {"support_score": 0.1},
                     {"stale_status": "superseded"}, {"stale_status": "unverifiable"},
                     {"conflict_status": "unresolved"}, {"conflict_status": "resolved_alternative"},
                     {"namespace": "other"}, {"workspace": "other"},
                     {"visibility": "private", "owner_agent": "other", "owner_deployment": "other"},
                     {"source": "canary"}, {"memory_type": "preference", "preference_state": "revoked"},
                     {"category": "operational"},
                     *({"category": c} for c in ("secret", "prompt_injection", "do_not_remember", "deleted", "query_negative")))
        for values in mutations:
            with self.subTest(values=values):
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE memories SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                               (*values.values(), self.old["id"]))
                self.assert_ids([], as_of="2026-01-05T00:00:00Z", prefetch=True)
                with self.store._connection(write=True) as db:
                    db.execute("UPDATE memories SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                               (*(original[k] for k in values), self.old["id"]))
        with self.store._connection(write=True) as db:
            db.execute("INSERT INTO retention VALUES(?,?,?)", (self.old["id"], "2026-01-04T00:00:00Z", "delete"))
        self.assert_ids([], as_of="2026-01-05T00:00:00Z")
        # No general weakening of support_decision for inactive rows.
        self.assertFalse(support_decision(original).supported)

    def test_correction_preserves_retention_end_and_preference_type(self):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET memory_type=?,preference_state=?,t_invalid=? WHERE id=?",
                       ("preference", "active", "2026-01-30T00:00:00Z", self.old["id"]))
            db.execute("INSERT INTO retention VALUES(?,?,?)", (self.old["id"], "2026-01-25T00:00:00Z", "suppress"))
        new = self.correct()
        self.assertEqual((new["memory_type"], new["preference_state"], new["t_invalid"]),
                         ("preference", "active", "2026-01-30T00:00:00Z"))
        self.assert_ids([new["id"]], as_of="2026-01-24T00:00:00Z")
        self.assert_ids([], as_of="2026-01-25T00:00:00Z")
        with self.assertRaises(ValueError):
            self.correct(new, t_valid="2026-01-30T00:00:00Z")

    def test_malformed_legacy_validity_end_cannot_be_repaired_by_correction(self):
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET t_invalid=? WHERE id=?", ("legacy-invalid", self.old["id"]))
        self.assert_ids([], as_of="2026-01-05T00:00:00Z")
        with self.assertRaises(ValueError):
            self.correct()
        self.assertEqual(self.store.correction_history(self.old["id"])["event_count"], 0)
        self.assert_ids([], as_of="2026-01-05T00:00:00Z")

    def test_historical_entity_neighbor_remains_evidence_without_relaxing_query_support(self):
        seed = remember_verified(self.store, "Atlas gateway owner is Mira", "fixture", t_valid="2026-01-01T00:00:00Z")
        neighbor = remember_verified(self.store, "Mira belongs to Platform team", "fixture", t_valid="2026-01-01T00:00:00Z")
        new = self.correct(neighbor, content="Mira belongs to Systems team")
        for instant, wanted in (("2026-01-05T00:00:00Z", neighbor), ("2026-01-10T00:00:00Z", new)):
            for rows in self.results("Atlas gateway owner team", as_of=instant):
                self.assertEqual({r["id"] for r in rows}, {seed["id"], wanted["id"]})
            for rows in self.results("Atlas gateway owner team birthday", as_of=instant):
                self.assertEqual(rows, [])
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_complete=0 WHERE id=?", (neighbor["id"],))
        for rows in self.results("Atlas gateway owner team", as_of="2026-01-05T00:00:00Z"):
            self.assertEqual(rows, [])

    def test_replay_direct_and_service_bind_actor_scope_and_changed_payload(self):
        args = dict(id=self.old["id"], content="Project timeout is 45 seconds", source="user:evidence", request_id="service-key")
        first = self.service.dispatch("correct", args, principal=self.actor)
        self.assertEqual(first, self.service.dispatch("correct", args, principal=self.actor))
        self.bound(first)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch("correct", dict(args, source="changed"), principal=self.actor)
        with self.assertRaises(IdempotencyConflict):
            self.service.dispatch("correct", args, principal=Identity("other", "deploy", "w"))
        other = Service(Store(self.path, namespace="n", workspace="elsewhere"))
        with self.assertRaises(ValueError):
            other.dispatch("correct", args, principal=self.actor)
        direct_args = dict(id=first["id"], content="Project timeout is 60 seconds", source="user:direct", request_id="direct-key")
        second = self.store.correct(**direct_args, principal=self.actor)
        self.assertEqual(second, self.store.correct(**direct_args, principal=self.actor))
        self.bound(second)
        with self.assertRaises(ValueError):
            self.store.correct(**dict(direct_args, content="changed"), principal=self.actor)
        with self.assertRaises(ValueError):
            self.store.correct(**direct_args, principal=Identity("other", "deploy", "w"))
        report = self.store.correction_history(second["id"])
        self.assertEqual([e["request_id"] for e in report["events"]], ["service-key", "direct-key"])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE operation=? AND outcome=?", ("correct", "ok")).fetchone()[0], 1)

    def test_missing_null_request_ids_and_atomic_audit_failure(self):
        first = self.correct()
        second = self.correct(first, request_id=None)
        self.assertEqual([e["request_id"] for e in self.store.correction_history(second["id"])["events"]], [None, None])
        with self.store._connection() as db:
            before = list(db.iterdump())
        with patch.object(self.service, "_audit", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                self.correct(second, request_id="rollback")
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_history_and_inspect_authorize_every_revision_and_do_not_write(self):
        new = self.correct()
        with self.assertRaises(ContractPermissionError):
            self.service.dispatch("correction_history", {"id": new["id"]})
        for field in ("namespace", "workspace", "actor"):
            with self.assertRaises(UnsupportedArgument):
                self.service.dispatch("correction_history", {"id": new["id"], field: "spoof"}, principal=self.actor)
        with self.store._connection(write=True) as db:
            db.execute("UPDATE memories SET visibility=?,owner_agent=?,owner_deployment=? WHERE id=?",
                       ("private", "hidden", "hidden", self.old["id"]))
        with self.assertRaises(ValueError):
            self.store.correction_history(self.old["id"], principal=self.actor)
        self.assertEqual(self.store.correction_history(new["id"], principal=self.actor)["events"], [])
        self.assertEqual([r["id"] for r in self.store.inspect(new["id"], principal=self.actor)["history"]], [new["id"]])
        with self.store._connection() as db:
            before = list(db.iterdump())
        self.service.dispatch("correction_history", {"id": new["id"]}, principal=self.actor)
        self.results(as_of="2026-01-05T00:00:00Z")
        with self.store._connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_concurrent_correction_retries_create_one_event(self):
        from concurrent.futures import ThreadPoolExecutor
        def apply(_):
            return self.correct(request_id="concurrent-key")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(apply, range(8)))
        self.assertTrue(all(r == results[0] for r in results))
        self.assertEqual(self.store.correction_history(self.old["id"])["event_count"], 1)

    def test_provider_read_only_history_and_mutation_scope_rejection(self):
        self.correct()
        provider = PalimpsestProvider({})
        provider.read_only = True
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix("memory_"), args, principal=self.actor)
        history = json.loads(provider.handle_tool_call("memory_correction_history", {"id": self.old["id"]}))
        self.assertEqual(history["event_count"], 1)
        rejected = json.loads(provider.handle_tool_call("memory_correct", {"id": self.old["id"], "content": "wrong", "source": "test"}))
        self.assertEqual(rejected["error"], "evaluation provider is read-only")
        for field in ("namespace", "workspace", "actor"):
            if field == "actor":
                with self.assertRaises(UnsupportedArgument):
                    self.service.dispatch("correct", {"id": self.old["id"], "content": "wrong", "source": "test", field: "spoof"}, principal=self.actor)
            else:
                response = json.loads(provider.handle_tool_call("memory_correction_history", {"id": self.old["id"], field: "spoof"}))
                self.assertEqual(response["error"], "scope and endpoint are server-controlled")

    def test_public_adapters_select_same_current_and_historical_revisions(self):
        from adapters.global_http import serve
        from adapters import palimpsest_mcp
        new = self.correct(request_id="adapter-key")
        with patch.dict(os.environ, {"PALIMPSEST_NAMESPACE": "n"}):
            server = serve(self.path, "127.0.0.1", 0, "fixture-token", agent="reviewer", deployment="deploy", workspace="w")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/v1/dispatch"
        def http(op, args, token="fixture-token"):
            req = Request(url, data=json.dumps({"operation": op, "args": args}).encode(),
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with urlopen(req, timeout=5) as response:
                return json.loads(response.read())["result"]
        def cli(*args):
            stdout = io.StringIO()
            with patch.object(sys, "argv", ["palimpsest", "--db", str(self.path), "--namespace", "n", "--workspace", "w", *args]), contextlib.redirect_stdout(stdout):
                cli_main()
            return json.loads(stdout.getvalue())
        provider = PalimpsestProvider({})
        provider._call = lambda name, args, retry=False: self.service.dispatch(name.removeprefix("memory_"), args, principal=self.actor)
        with patch.object(palimpsest_mcp, "_service", Service(self.store)):
            for as_of, expected in ((None, new), ("2026-01-05T00:00:00Z", self.old), ("2026-01-10T00:00:00Z", new)):
                args = {"query": "Project timeout", "as_of": as_of}
                responses = [http(op, args) for op in ("search", "search_hybrid", "embedding_search")]
                responses += [palimpsest_mcp.memory_search(**args), palimpsest_mcp.memory_search_hybrid(**args), palimpsest_mcp.memory_embedding_search(**args)]
                responses += [json.loads(provider.handle_tool_call(name, args)) for name in ("memory_search_hybrid", "memory_embedding_search")]
                responses.append(cli("search", "Project timeout", *(["--as-of", as_of] if as_of else [])))
                for response in responses:
                    self.assertEqual([r["id"] for r in response["results"]], [expected["id"]])
                    self.assertEqual(response["as_of"], as_of)
                    self.assertEqual(response["retrieval_status"], "supported")
            histories = [http("correction_history", {"id": new["id"]}), cli("correction_history", new["id"]),
                         palimpsest_mcp.memory_correction_history(new["id"]),
                         json.loads(provider.handle_tool_call("memory_correction_history", {"id": new["id"]}))]
            for report in histories:
                self.assertEqual(report["events"][0]["request_id"], "adapter-key")
                self.assertEqual(report["events"][0]["actor"], "reviewer:deploy")
            # Exercise correction ingress, not just wrapper signatures.
            third = palimpsest_mcp.memory_correct(new["id"], "Project timeout is 60 seconds", "user:mcp", request_id="mcp-key", t_valid="2026-01-20T00:00:00Z")
            self.assertEqual(third, palimpsest_mcp.memory_correct(new["id"], "Project timeout is 60 seconds", "user:mcp", request_id="mcp-key", t_valid="2026-01-20T00:00:00Z"))
            self.bound(third)
            fourth = cli("correct", third["id"], "Project timeout is 90 seconds", "--source", "user:cli", "--t-valid", "2026-01-25T00:00:00Z", "--request-id", "cli-key")
            self.assertEqual(fourth["parent_id"], third["id"])
            self.bound(fourth)
        http_args = dict(id=fourth["id"], content="Project timeout is 120 seconds", source="user:http", request_id="http-key", t_valid="2026-01-28T00:00:00Z")
        fifth = http("correct", http_args)
        self.assertEqual(fifth, http("correct", http_args))
        self.bound(fifth)
        with self.assertRaises(HTTPError) as caught:
            http("correct", dict(http_args, source="changed"))
        self.assertEqual(caught.exception.code, 409)
        caught.exception.close()
        self.assertEqual(http("correction_history", {"id": fifth["id"]})["event_count"], 4)
        with self.assertRaises(HTTPError) as caught:
            http("correction_history", {"id": new["id"]}, token="invalid")
        self.assertEqual(caught.exception.code, 401)
        caught.exception.close()
        with self.assertRaises(HTTPError) as caught:
            http("correction_history", {"id": new["id"], "workspace": "spoof"})
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()
        schemas = {t["name"]: t["parameters"]["properties"] for t in TOOLS}
        self.assertIn("t_valid", schemas["memory_correct"])
        self.assertIn("request_id", schemas["memory_correct"])


if __name__ == "__main__":
    unittest.main()
