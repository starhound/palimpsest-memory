"""Both Hermes memory write paths submit explicit protected proposals.

Runs the real Hermes ``memory`` tool and authority store against the
in-process protected OpenSearch authority fixture.  Foreground tool calls and
the unattended background-review write path both reach the same store; no
MEMORY.md / USER.md file fallback is created.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
HERMES_SOURCE = Path(os.environ.get("PALIMPSEST_HERMES_SOURCE", REPO / ".ci-hermes-source"))
if HERMES_SOURCE.is_dir() and str(HERMES_SOURCE) not in sys.path:
    sys.path.insert(0, str(HERMES_SOURCE))

try:
    from tools.memory_tool import memory_tool
    from tools.skill_provenance import (is_unattended_review, reset_current_write_origin,
                                        set_current_write_origin)
    from integrations.hermes.plugin.authority_store import AuthoritySettings, PalimpsestMemoryStore
    from palimpsest import authority_client
    HERMES_IMPORT_ERROR = ""
except Exception as exc:  # noqa: BLE001 - a checkout without Hermes skips this module
    HERMES_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

from palimpsest import opensearch_proposal_review as proposals
from tests.test_opensearch_protected_proposals import ProposalEnvironment


class _BridgeClient:
    """Test transport: routes AuthorityClient-classified tools to the MCP app."""

    def __init__(self, client, namespace, workspace, read_token, write_token):
        self.client = client
        self.namespace, self.workspace = namespace, workspace
        self._read_token, self._write_token = read_token, write_token

    def _rpc(self, tool, arguments, token):
        result = self.client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                 "params": {"name": tool, "arguments": arguments}}).json()["result"]
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        if "structuredContent" not in result:
            return json.loads(result["content"][0]["text"])
        return result["structuredContent"]

    def health(self, *, write=False):
        token = self._write_token if write else self._read_token
        status = self._rpc("memory_health", {}, token)
        if (status.get("status") != "ok" or status.get("engine") != "Palimpsest"
                or status.get("memory_backend") != "opensearch"
                or status.get("authoritative") is not True
                or status.get("namespace") != self.namespace
                or status.get("workspace") != self.workspace):
            raise RuntimeError("scope not confirmed")
        if status.get("credential_role") != ("write" if write else "read"):
            raise RuntimeError("credential role not confirmed")
        return status

    def call(self, tool, arguments):
        if tool == "memory_health" and not arguments:
            return self.health()
        if tool in authority_client._WRITE_TOOLS:
            self.health(write=True)
            return self._rpc(tool, arguments, self._write_token)
        if tool in authority_client._READ_TOOLS:
            return self._rpc(tool, arguments, self._read_token)
        raise RuntimeError("unsupported authority tool")


@unittest.skipIf(HERMES_IMPORT_ERROR, f"Hermes checkout unavailable: {HERMES_IMPORT_ERROR}")
class HermesProtectedProposalPathTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("SQLite forbidden")))
        self.env = ProposalEnvironment()
        self.client = self.enterContext(TestClient(
            self.env.app, base_url="http://127.0.0.1:15321", client=("127.0.0.1", 12345)))
        self.reviewer = self.env.principal("reviewer")
        self.proposer_principal_id = self.env.records["proposer"]["principal_id"]
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        (self.home / "palimpsest").mkdir()
        settings = AuthoritySettings(
            endpoint="http://127.0.0.1:15321/mcp", namespace=self.env.namespace,
            workspace=self.env.workspace, read_token_file=None, write_token_file=None,
            auto_approve_background=True, hermes_home=self.home,
            read_token="r" * 40, write_token="w" * 40)
        bridge = _BridgeClient(self.client, self.env.namespace, self.env.workspace,
                               self.env.tokens["reader"], self.env.tokens["proposer"])
        self.store = PalimpsestMemoryStore(settings, client=bridge)
        self.proposals_seen = []

    def call_tool(self, action, origin, **arguments):
        if origin == "foreground":
            return json.loads(memory_tool(action=action, target="memory", store=self.store,
                                          **arguments))
        self.assertTrue(is_unattended_review() is False)
        token = set_current_write_origin("background_review")
        try:
            self.assertTrue(is_unattended_review() is True)
            return json.loads(memory_tool(action=action, target="memory", store=self.store,
                                          **arguments))
        finally:
            reset_current_write_origin(token)

    def approve(self, proposal_id, request_id):
        row = self.env.aggregate.get(proposal_id)
        payload = row["payload"]
        preview = proposals.preview(
            self.env.aggregate, self.env.authority, proposal_id, "approve",
            self.reviewer, self.env.registry.require_live_protected_capability)
        result = proposals.decide(
            self.env.aggregate, self.env.authority, proposal_id, "approve",
            preview["review_envelope_sha256"], preview["proposal_revision"], request_id,
            preview["intent_sha256"], preview["content_sha256"], None, self.reviewer,
            self.env.registry.require_live_protected_capability,
            lambda p, decision_id: self.env.registry.claim_protected_review_decision(
                p, "proposal_review", decision_id=decision_id))
        self.assertEqual(result["status"], "approved")
        self.proposals_seen.append((proposal_id, payload["operation"]))
        return result

    def assert_submitted(self, response, operation):
        self.assertTrue(response.get("success"), response)
        self.assertTrue(response.get("proposal_submitted"), response)
        self.assertTrue(response.get("applied") is False, response)
        self.assertTrue(response.get("review_required"), response)
        self.assertFalse(response.get("staged"), response)
        self.assertEqual(response.get("proposal_operation"), operation)
        self.assertEqual(response.get("proposal_status"), "pending")
        self.assertRegex(response["proposal_id"], r"^proposal-[0-9a-f]{64}$")
        self.assertTrue(response.get("proposal_id").startswith("proposal-"))
        row = self.env.aggregate.get(response["proposal_id"])
        self.assertEqual(row["payload"]["operation"], operation)
        self.assertEqual(row["payload"]["owner_actor"], self.proposer_principal_id)
        self.assertIn("Hermes built-in", row["payload"]["intent"])
        return response["proposal_id"]

    def exercise_origin(self, origin):
        before = len(self.env.authority_backend.documents)
        suffix = origin
        original = f"Synthetic {suffix} protected entry."
        added = self.call_tool("add", origin, content=original)
        add_id = self.assert_submitted(added, "add")
        self.assertEqual(len(self.env.authority_backend.documents), before)
        self.approve(add_id, f"approve-{suffix}-add")
        self.assertTrue(self.env.authority_backend.documents)
        self.assertEqual(sum(1 for doc in self.env.authority_backend.documents.values()
                             if doc["_source"].get("content") == original
                             and doc["_source"].get("state") == "active"), 1)
        self.store.load_from_disk()

        # Background review patch must propose an edit, not stage or mutate.
        corrected = f"Synthetic {suffix} protected entry edited."
        edited = self.call_tool("patch", origin, old_text=original, content=corrected)
        edit_id = self.assert_submitted(edited, "edit")
        target = [ident for ident, doc in self.env.authority_backend.documents.items()
                  if doc["_source"].get("content") == original
                  and doc["_source"].get("state") == "active"]
        self.assertEqual(len(target), 1)
        edit_row = self.env.aggregate.get(edit_id)["payload"]
        self.assertEqual((edit_row["target"], edit_row["expected_revision"]), (target[0], 1))
        self.assertEqual(self.env.authority.inspect(target[0])["content"], original)
        self.approve(edit_id, f"approve-{suffix}-edit")
        self.assertEqual(self.env.authority.inspect(target[0])["content"], corrected)
        self.assertEqual(self.env.authority.inspect(target[0])["revision"], 2)
        self.store.load_from_disk()

        forgotten = self.call_tool("remove", origin, old_text=corrected)
        forget_id = self.assert_submitted(forgotten, "forget")
        forget_row = self.env.aggregate.get(forget_id)["payload"]
        self.assertEqual((forget_row["target"], forget_row["expected_revision"]), (target[0], 2))
        self.assertIsNone(forget_row["content"])
        self.assertEqual(len(self.env.authority_backend.documents), before + 1)
        self.approve(forget_id, f"approve-{suffix}-forget")
        tombstone = self.env.authority_backend.documents[target[0]]["_source"]
        self.assertEqual((tombstone["state"], tombstone["revision"]), ("forgotten", 3))
        self.assertEqual(tombstone["retention_receipt"]["actor"], self.reviewer.principal_id)

    def test_foreground_path_submits_add_edit_forget_proposals(self):
        self.exercise_origin("foreground")
        self.assertEqual([operation for _, operation in self.proposals_seen],
                         ["add", "edit", "forget"])
        self.assertEqual(list(self.home.rglob("MEMORY.md")), [])
        self.assertEqual(list(self.home.rglob("USER.md")), [])

    def test_background_review_path_submits_add_edit_forget_proposals(self):
        self.exercise_origin("background")
        self.assertEqual([operation for _, operation in self.proposals_seen],
                         ["add", "edit", "forget"])
        self.assertEqual(list(self.home.rglob("MEMORY.md")), [])
        self.assertEqual(list(self.home.rglob("USER.md")), [])


if __name__ == "__main__":
    unittest.main()
