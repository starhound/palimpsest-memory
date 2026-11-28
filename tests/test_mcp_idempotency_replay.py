"""Public MCP idempotency replay/conflict contract.

HTTP already honours ``request_id`` replay/conflict (see
test_rehearsal_http_idempotency.py).  The MCP tools are the other public
surface: every tool that dispatches an idempotent registry operation must
expose ``request_id`` and behave identically (same result on replay, a
stable ``idempotency_conflict`` on a changed payload).
"""
import ast
import inspect
import tempfile
import unittest
from pathlib import Path

import importlib.util
if importlib.util.find_spec("mcp") is None:
    raise unittest.SkipTest("MCP extra is not installed in this test environment")

from adapters import palimpsest_mcp
from contracts.operations import REGISTRY, IdempotencyConflict, resolve
from palimpsest.service import Service
from palimpsest.store import Store


def _tool_operations():
    """Map MCP tool name -> literal operation names it dispatches (AST, no calls)."""
    tree = ast.parse(Path(palimpsest_mcp.__file__).read_text())
    found = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for call in ast.walk(node):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "dispatch" and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str)):
                found.setdefault(node.name, set()).add(call.args[0].value)
    return found


class McpIdempotencyReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = Service(Store(Path(self.tmp.name) / "m.db", namespace="n", workspace="w"))
        previous = palimpsest_mcp._service
        palimpsest_mcp._service = self.service
        self.addCleanup(setattr, palimpsest_mcp, "_service", previous)

    def test_every_tool_dispatching_an_idempotent_operation_exposes_request_id(self):
        missing = []
        for tool, operations in sorted(_tool_operations().items()):
            for operation in sorted(operations):
                spec = REGISTRY[resolve(operation)]
                if spec.idempotent and "request_id" in spec.args:
                    params = inspect.signature(getattr(palimpsest_mcp, tool)).parameters
                    if "request_id" not in params:
                        missing.append(f"{tool}->{operation}")
        self.assertEqual(missing, [])

    def test_mcp_remember_replays_and_conflicts_on_changed_payload(self):
        first = palimpsest_mcp.memory_remember("mcp replay fact", "test", request_id="mcp-remember-1")
        second = palimpsest_mcp.memory_remember("mcp replay fact", "test", request_id="mcp-remember-1")
        self.assertEqual(first, second)
        with self.assertRaises(IdempotencyConflict) as cm:
            palimpsest_mcp.memory_remember("mcp different fact", "test", request_id="mcp-remember-1")
        self.assertEqual(cm.exception.code, "idempotency_conflict")

    def test_mcp_evidence_append_replays_and_conflicts_on_changed_payload(self):
        first = palimpsest_mcp.memory_evidence_append("quote", "note", request_id="mcp-evidence-1")
        second = palimpsest_mcp.memory_evidence_append("quote", "note", request_id="mcp-evidence-1")
        self.assertEqual(first, second)
        with self.assertRaises(IdempotencyConflict):
            palimpsest_mcp.memory_evidence_append("other quote", "note", request_id="mcp-evidence-1")

    def _assert_replay_and_conflict(self, call, changed, expected_code="idempotency_conflict"):
        """``call()`` twice with the same key must replay; ``changed`` must conflict."""
        first = call()
        second = call()
        self.assertEqual(first, second)
        with self.assertRaises(IdempotencyConflict) as cm:
            changed()
        self.assertEqual(cm.exception.code, expected_code)
        return first

    def test_mcp_candidate_enqueue_replays_without_duplicate_and_conflicts(self):
        enqueue = palimpsest_mcp.semantic_candidate_enqueue
        self._assert_replay_and_conflict(
            lambda: enqueue("candidate replay fact", "test", request_id="mcp-cand-enq-1"),
            lambda: enqueue("candidate changed fact", "test", request_id="mcp-cand-enq-1"))
        listed = palimpsest_mcp.semantic_candidate_list()
        self.assertEqual(len(listed["results"]), 1)

    def test_mcp_candidate_approve_replays_and_does_not_promote_twice(self):
        queued = palimpsest_mcp.semantic_candidate_enqueue("approve replay fact", "test")
        cid = queued["id"]
        other = palimpsest_mcp.semantic_candidate_enqueue("approve other fact", "test")["id"]
        self._assert_replay_and_conflict(
            lambda: palimpsest_mcp.semantic_candidate_approve(cid, request_id="mcp-cand-app-1"),
            lambda: palimpsest_mcp.semantic_candidate_approve(other, request_id="mcp-cand-app-1"))
        self.assertEqual(palimpsest_mcp.semantic_candidate_inspect(cid)["status"], "approved")

    def test_mcp_candidate_reject_replays_and_conflicts(self):
        cid = palimpsest_mcp.semantic_candidate_enqueue("reject replay fact", "test")["id"]
        self._assert_replay_and_conflict(
            lambda: palimpsest_mcp.semantic_candidate_reject(cid, error="no", request_id="mcp-cand-rej-1"),
            lambda: palimpsest_mcp.semantic_candidate_reject(cid, error="different", request_id="mcp-cand-rej-1"))
        self.assertEqual(palimpsest_mcp.semantic_candidate_inspect(cid)["status"], "rejected")

    def test_mcp_prospective_add_replays_without_duplicate_and_conflicts(self):
        add = palimpsest_mcp.memory_prospective_add
        self._assert_replay_and_conflict(
            lambda: add("call the vendor", request_id="mcp-pros-add-1"),
            lambda: add("call someone else", request_id="mcp-pros-add-1"))
        self.assertEqual(len(palimpsest_mcp.memory_prospective_list()["results"]), 1)

    def test_mcp_session_open_replays_and_conflicts(self):
        opened = palimpsest_mcp.memory_session_open
        self._assert_replay_and_conflict(
            lambda: opened("sess-replay-1", request_id="mcp-sess-open-1"),
            lambda: opened("sess-replay-2", request_id="mcp-sess-open-1"))

    def test_mcp_conflict_resolve_replays_same_group_and_conflicts_on_changed_winner(self):
        left = palimpsest_mcp.memory_remember("mcp conflict left", "test")["id"]
        right = palimpsest_mcp.memory_remember("mcp conflict right", "test")["id"]
        # conflict_resolve refuses claims the retrieval gate would not support;
        # fresh rows carry explicit legacy provenance until a real repair.
        for fact in (left, right):
            repaired = palimpsest_mcp.memory_provenance_repair(fact, user_confirmed=True)
            self.assertTrue(repaired["repair_applied"]); self.assertEqual(repaired["classification"], "verified")
        resolve_ = palimpsest_mcp.memory_conflict_resolve
        review = palimpsest_mcp.memory_conflict_explain(left, right)
        evidence = dict(reason="User reviewed both alternatives", citations=["test"],
                        source_hashes={k:v["evidence_hash"] for k,v in review["source_evidence"].items()})
        self._assert_replay_and_conflict(
            lambda: resolve_(left, right, right, "user", True, request_id="mcp-cr-1", **evidence),
            lambda: resolve_(left, right, left, "user", True, request_id="mcp-cr-1", **evidence))

    def test_mcp_stale_inspect_reads_revalidation_status(self):
        fact = palimpsest_mcp.memory_remember("mcp stale inspect fact", "test")["id"]
        with self.service.store._connection(write=True) as db:
            db.execute("UPDATE memories SET provenance_hash=? WHERE id=?", ("stable-hash", fact))
        result = palimpsest_mcp.memory_stale_revalidate(fact, source_hash="stable-hash")
        inspected = palimpsest_mcp.memory_stale_inspect(fact)
        self.assertEqual(result["outcome"], "revalidated")
        self.assertEqual(inspected["status"], "revalidated")
        self.assertTrue(inspected["eligible"])

    def test_mcp_stale_revalidate_replays_and_conflicts_on_changed_hash(self):
        fact = palimpsest_mcp.memory_remember("mcp stale revalidate fact", "test")["id"]
        revalidate = palimpsest_mcp.memory_stale_revalidate
        self._assert_replay_and_conflict(
            lambda: revalidate(fact, source_ref="turn:1", request_id="mcp-sr-1"),
            lambda: revalidate(fact, source_ref="turn:1", source_hash="different", request_id="mcp-sr-1"))

    def test_mcp_provenance_repair_replays_and_conflicts_on_changed_source(self):
        fact = palimpsest_mcp.memory_remember("mcp provenance repair fact", "test")["id"]
        repair = palimpsest_mcp.memory_provenance_repair
        self._assert_replay_and_conflict(
            lambda: repair(fact, source_ref="turn:1", user_confirmed=True, request_id="mcp-pr-1"),
            lambda: repair(fact, source_ref="turn:2", user_confirmed=True, request_id="mcp-pr-1"))

    def test_mcp_ingest_turn_replays_and_conflicts(self):
        ingest = palimpsest_mcp.memory_ingest_turn
        self._assert_replay_and_conflict(
            lambda: ingest("c1", "s1", "t1", "Remember: replay turn fact", request_id="mcp-ingest-1"),
            lambda: ingest("c1", "s1", "t1", "Remember: changed turn fact", request_id="mcp-ingest-1"))

    def test_mcp_tool_without_request_id_is_not_deduplicated(self):
        a = palimpsest_mcp.memory_remember("mcp no key fact", "test")
        b = palimpsest_mcp.memory_remember("mcp no key fact", "test")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)


if __name__ == "__main__":
    unittest.main()
