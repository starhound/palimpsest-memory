"""Recoverable exactly-once confirmed decision audit tests (offline synthetic).

Covers durable confirmation-intent persistence, authorized recovery separate
from read-only receipt lookup, before/after preview expiry, append failure
before write, lost append reply after write, no proof => no confirmation, and
concurrent independent worker processes with audit chain integrity.
"""
from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.test_opensearch_proposal_decision_winner import _Harness

WORKER = r"""
import json, sys, urllib.request, urllib.error
cfg = json.load(sys.stdin)
payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": cfg["tool"], "arguments": cfg["arguments"]}}
request = urllib.request.Request(cfg["url"], data=json.dumps(payload).encode(),
    headers={"Accept": "application/json, text/event-stream",
             "Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"})
with urllib.request.urlopen(request, timeout=20) as response:
    result = json.loads(response.read())["result"]
print(json.dumps(result))
"""


def _expires(preview):
    return datetime.fromisoformat(preview["expires_at"].replace("Z", "+00:00"))


class ProposalAuditRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.h = _Harness(self)
        self.addCleanup(self.h.close)

    def _submit(self, operation="add", key="recover", *, seed=None):
        h = self.h
        if operation == "add":
            prop = h.submit("add", f"Recoverable {key} audit.", key + "-submit",
                            content=f"Synthetic {key} recoverable fact.",
                            source="hermes-builtin:memory", category="general")
        elif operation == "edit":
            prop = h.submit("edit", f"Recoverable {key} audit.", key + "-submit",
                            target=seed, expected_revision=1,
                            content=f"Synthetic {key} edited recoverable fact.",
                            source="hermes-builtin:memory")
        else:
            prop = h.submit("forget", f"Recoverable {key} audit.", key + "-submit",
                            target=seed, expected_revision=1)
        preview = h.preview(prop["proposal_id"])
        args = h.decision_args(prop, preview, key + "-decide")
        return prop, preview, args

    def _commit_with_audit_failure(self, prop, preview, args):
        h = self.h
        with patch.object(h.env.audit, "append", side_effect=RuntimeError("audit unavailable")):
            failed = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
        self.assertTrue(failed.get("isError"), failed)
        self.assertIn("audit append failed", failed["content"][0]["text"])
        row = h.env.aggregate.get(prop["proposal_id"])
        self.assertEqual(row["status"], "reviewed")
        self.assertEqual(h.env.aggregate.get(prop["proposal_id"])["payload"]["operation_receipt"]["request_id"],
                         args["request_id"])
        self.assertFalse([e for e in h.decide_events()
                          if e.get("details", {}).get("proposal_id") == prop["proposal_id"]])
        receipt = h.ok("memory_proposal_receipt", {
            "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
        }, h.env.tokens["receipt"])
        self.assertTrue(receipt["committed"] and receipt["read_only"])
        intent = row["payload"]["confirmation_intent"]
        self.assertEqual(len(intent["event_id"]), 64)
        self.assertEqual(intent["decision_actor"], h.env.records["reviewer"]["principal_id"])
        self.assertEqual(intent["event"]["operation"], "proposal_decide")
        self.assertEqual(intent["event"]["outcome"], "confirmed")
        return row, receipt, intent

    def _assert_confirmed_once(self, proposal_id, intent, *, authority_before=None):
        h = self.h
        events = h.decide_events()
        self.assertEqual(len(events), 1, events)
        event = events[0]
        self.assertEqual(event["outcome"], "confirmed")
        self.assertEqual(event["request_id"], intent["event_id"])
        for key in ("principal", "operation", "resource", "outcome", "details"):
            self.assertEqual(event[key], intent["event"][key])
        report = h.env.audit.verify()
        self.assertTrue(report["valid"], report)
        if authority_before is not None:
            self.assertEqual(h.env.authority_backend.documents, authority_before)

    def test_recover_confirmed_audit_before_and_after_expiry_add_edit_forget_reject(self):
        for phase in ("before", "after"):
            for operation in ("add", "edit", "forget"):
                with self.subTest(phase=phase, operation=operation):
                    with _Harness(self) as h:
                        self.h = h
                        seed = None
                        if operation in ("edit", "forget"):
                            seed = h.env.authority.remember(
                                "Synthetic seed base fact.", "hermes-builtin:memory", "general")["id"]
                        prop, preview, args = self._submit(operation, key=f"{phase}-{operation}", seed=seed)
                        if operation == "edit":
                            # Seed live precondition for preview.
                            pass
                        row, receipt, intent = self._commit_with_audit_failure(prop, preview, args)
                        authority_before = copy.deepcopy(h.env.authority_backend.documents)
                        proposal_before = copy.deepcopy(row)
                        expires = _expires(preview)
                        clock = expires + timedelta(seconds=1) if phase == "after" else expires - timedelta(seconds=10)
                        with patch("palimpsest.opensearch_proposal_review._utcnow", return_value=clock):
                            # Read-only receipt lookup still appends nothing.
                            lookup = h.ok("memory_proposal_receipt", {
                                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                            }, h.env.tokens["receipt"])
                            self.assertTrue(lookup["read_only"])
                            self.assertEqual(h.decide_events(), [])
                            result = h.ok("memory_proposal_confirm", {
                                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                            }, h.env.tokens["reviewer"])
                            self.assertTrue(result["committed"] and result["confirmed_audit"])
                            self.assertFalse(result["read_only"])
                            self.assertEqual(result["decision_audit_event_id"], intent["event_id"])
                            # Idempotent exact repeat adds no duplicate.
                            again = h.ok("memory_proposal_confirm", {
                                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                            }, h.env.tokens["reviewer"])
                            self.assertEqual(again["decision_audit_event_id"], intent["event_id"])
                            # Other principals and read-only receipt capability cannot recover.
                            for role in ("proposer", "receipt", "reader", "writer"):
                                h.refused("memory_proposal_confirm", {
                                    "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                                }, h.env.tokens[role], "request_denied")
                            h.refused("memory_proposal_confirm", {
                                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                            }, h.env.tokens["reviewer_two"], "request_denied")
                        self._assert_confirmed_once(prop["proposal_id"], intent, authority_before=authority_before)
                        self.assertEqual(h.env.aggregate.get(prop["proposal_id"]), proposal_before)
                        self.assertEqual(h.env.aggregate.get(prop["proposal_id"])["payload"]["operation_receipt"],
                                         row["payload"]["operation_receipt"])
                        # Post-expiry decision retry stays refused and appends nothing.
                        with patch("palimpsest.opensearch_proposal_review._utcnow",
                                   return_value=expires + timedelta(seconds=1)):
                            h.refused("memory_proposal_decide", args, h.env.tokens["reviewer"], "conflict")
                        self.assertEqual(len(h.decide_events()), 1)

        # Reject decision confirmation recovery: zero memory effect, one audit.
        with _Harness(self) as h:
            self.h = h
            prop = h.submit("add", "Recoverable reject audit.", "reject-recover-submit",
                            content="Synthetic reject recoverable fact.",
                            source="hermes-builtin:memory", category="general")
            preview = h.preview(prop["proposal_id"], "reject")
            args = h.decision_args(prop, preview, "reject-recover-decide", decision="reject")
            row, receipt, intent = self._commit_with_audit_failure(prop, preview, args)
            self.assertEqual(receipt["receipt"]["decision"], "rejected")
            self.assertEqual(h.env.authority_backend.documents, {})
            result = h.ok("memory_proposal_confirm", {
                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
            }, h.env.tokens["reviewer"])
            self.assertTrue(result["confirmed_audit"])
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(len(h.decide_events()), 1)
            self.assertEqual(h.decide_events()[0]["details"]["proposal_decision_id"], "rejected")

    def test_append_failure_before_write_lost_reply_after_write_and_no_proof(self):
        with _Harness(self) as h:
            self.h = h
            prop, preview, args = self._submit("add", key="before")
            row, receipt, intent = self._commit_with_audit_failure(prop, preview, args)
            authority_before = copy.deepcopy(h.env.authority_backend.documents)
            # Append still fails before writing: recovery refuses, no confirmation.
            with patch.object(h.env.audit, "append", side_effect=RuntimeError("still down")):
                h.refused("memory_proposal_confirm", {
                    "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                }, h.env.tokens["reviewer"], "conflict")
            self.assertEqual(h.decide_events(), [])
            self.assertEqual(h.env.authority_backend.documents, authority_before)
            # A fake success that writes nothing is not proof either.
            with patch.object(h.env.audit, "append", return_value={"sequence": 1, "entry_hash": "0" * 64}):
                h.refused("memory_proposal_confirm", {
                    "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                }, h.env.tokens["reviewer"], "conflict")
            self.assertEqual(h.decide_events(), [])
            # Restored chain recovers exactly one confirmed audit.
            h.ok("memory_proposal_confirm", {
                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
            }, h.env.tokens["reviewer"])
            self._assert_confirmed_once(prop["proposal_id"], intent, authority_before=authority_before)

        # Lost reply after append: append commits then raises; readback proves it
        # and concurrent fresh workers do not duplicate the event.
        with _Harness(self) as h:
            self.h = h
            prop, preview, args = self._submit("add", key="lostreply")
            row, receipt, intent = self._commit_with_audit_failure(prop, preview, args)
            authority_before = copy.deepcopy(h.env.authority_backend.documents)
            original_append = h.env.audit.append

            def append_then_lose_reply(event):
                original_append(event)
                raise RuntimeError("append acknowledgement lost")

            with patch.object(h.env.audit, "append", side_effect=append_then_lose_reply):
                result = h.ok("memory_proposal_confirm", {
                    "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                }, h.env.tokens["reviewer"])
            self.assertTrue(result["confirmed_audit"])
            self.assertTrue(result["append_reply_lost"])
            self._assert_confirmed_once(prop["proposal_id"], intent, authority_before=authority_before)
            # Retry after the lost reply remains idempotent.
            again = h.ok("memory_proposal_confirm", {
                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
            }, h.env.tokens["reviewer"])
            self.assertEqual(again["decision_audit_event_id"], intent["event_id"])
            self.assertEqual(len(h.decide_events()), 1)

        # Adapter must not report confirmed success when append only fakes success.
        with _Harness(self) as h:
            self.h = h
            prop, preview, args = self._submit("add", key="fakesuccess")
            with patch.object(h.env.audit, "append",
                              return_value={"sequence": 1, "entry_hash": "1" * 64}):
                result = h.rpc("memory_proposal_decide", args, h.env.tokens["reviewer"])
            self.assertTrue(result.get("isError"), result)
            self.assertEqual(h.env.aggregate.get(prop["proposal_id"])["status"], "reviewed")
            self.assertEqual(h.decide_events(), [])
            intent = h.env.aggregate.get(prop["proposal_id"])["payload"]["confirmation_intent"]
            # Recovery also refuses a fake success without proof.
            with patch.object(h.env.audit, "append",
                              return_value={"sequence": 1, "entry_hash": "1" * 64}):
                h.refused("memory_proposal_confirm", {
                    "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
                }, h.env.tokens["reviewer"], "conflict")
            self.assertEqual(h.decide_events(), [])
            h.ok("memory_proposal_confirm", {
                "proposal_id": prop["proposal_id"], "request_id": args["request_id"],
            }, h.env.tokens["reviewer"])
            self._assert_confirmed_once(prop["proposal_id"], intent)

    def test_concurrent_fresh_worker_processes_recover_once_and_keep_chain_valid(self):
        h = self.h
        prop, preview, args = self._submit("add", key="processes")
        row, receipt, intent = self._commit_with_audit_failure(prop, preview, args)
        authority_before = copy.deepcopy(h.env.authority_backend.documents)

        import uvicorn
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(h.env.app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.01)
        self.assertTrue(server.started, "loopback authority did not start")
        url = f"http://127.0.0.1:{port}/mcp"

        def launch_worker():
            cfg = {"url": url, "tool": "memory_proposal_confirm",
                   "token": h.env.tokens["reviewer"],
                   "arguments": {"proposal_id": prop["proposal_id"], "request_id": args["request_id"]}}
            return subprocess.Popen([sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # First prove concurrent fresh workers without lost replies.
            workers = [launch_worker(), launch_worker()]
            outputs = [process.communicate(json.dumps({
                "url": url, "tool": "memory_proposal_confirm",
                "token": h.env.tokens["reviewer"],
                "arguments": {"proposal_id": prop["proposal_id"], "request_id": args["request_id"]},
            }), timeout=30) for process in workers]
            for process, (stdout, stderr) in zip(workers, outputs):
                self.assertEqual(process.returncode, 0, stderr)
                result = json.loads(stdout)
                self.assertFalse(result.get("isError"), result)
                payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                self.assertTrue(payload["confirmed_audit"], payload)
            self._assert_confirmed_once(prop["proposal_id"], intent, authority_before=authority_before)

            # Lost replies from concurrent workers on a fresh decision: append
            # commits then raises in every worker; readback still confirms once.
            prop2, preview2, args2 = self._submit("add", key="lostconcurrent")
            row2, _, intent2 = self._commit_with_audit_failure(prop2, preview2, args2)
            original_append = h.env.audit.append

            def append_then_lose_reply(event):
                original_append(event)
                raise RuntimeError("lost append reply")

            with patch.object(h.env.audit, "append", side_effect=append_then_lose_reply):
                cfg2 = {"url": url, "tool": "memory_proposal_confirm",
                        "token": h.env.tokens["reviewer"],
                        "arguments": {"proposal_id": prop2["proposal_id"],
                                      "request_id": args2["request_id"]}}
                workers = [subprocess.Popen([sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                           for _ in range(2)]
                outputs = [process.communicate(json.dumps(cfg2), timeout=30) for process in workers]
            for process, (stdout, stderr) in zip(workers, outputs):
                self.assertEqual(process.returncode, 0, stderr)
                result = json.loads(stdout)
                self.assertFalse(result.get("isError"), result)
                payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
                self.assertTrue(payload["confirmed_audit"], payload)
                self.assertTrue(payload["append_reply_lost"], payload)
            events2 = [e for e in h.env.audit.read() if e["request_id"] == intent2["event_id"]]
            self.assertEqual(len(events2), 1)
            self.assertTrue(h.env.audit.verify()["valid"])
            self.assertEqual(len(h.decide_events()), 2)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


    def test_independent_process_pre_commit_refusal_and_post_commit_lost_ack_recovery_after_expiry(self):
        h = self.h

        import uvicorn
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(h.env.app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.01)
        self.assertTrue(server.started, "loopback authority did not start")
        url = f"http://127.0.0.1:{port}/mcp"

        def run_worker(tool, arguments):
            cfg = {"url": url, "tool": tool, "token": h.env.tokens["reviewer"],
                   "arguments": arguments}
            process = subprocess.Popen(
                [sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stdout, stderr = process.communicate(json.dumps(cfg), timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            return json.loads(stdout)

        def claim_create(method, path, body):
            payload = body.get("payload") if isinstance(body, dict) else None
            return (method == "PUT" and str(path).startswith("/_create/")
                    and isinstance(payload, dict)
                    and payload.get("kind") == "memory_proposal_decision_claim")

        try:
            # Pause immediately before the storage commit inside a fresh worker
            # process, advance the authority clock past expiry, then release.
            # No durable decision or effect may exist, now or on a fresh retry.
            prop = h.submit("add", "Independent pre-commit pause.",
                            "proc-pre-submit", content="Synthetic process pre fact.",
                            source="hermes-builtin:memory", category="general")
            preview = h.preview(prop["proposal_id"])
            args = h.decision_args(prop, preview, "proc-pre-decide")
            expires = _expires(preview)
            held, release = threading.Event(), threading.Event()
            original = h.env.candidate_backend._request

            def pause_before(method, path, body=None, **kw):
                if claim_create(method, path, body):
                    held.set()
                    self.assertTrue(release.wait(15), "pre-commit worker pause timed out")
                return original(method, path, body, **kw)

            clock = {"now": expires - timedelta(seconds=10)}
            with patch.object(h.env.candidate_backend, "_request", side_effect=pause_before), \
                    patch("palimpsest.opensearch_proposal_review._utcnow",
                          side_effect=lambda: clock["now"]):
                process = subprocess.Popen(
                    [sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stdin.write(json.dumps({
                    "url": url, "tool": "memory_proposal_decide",
                    "token": h.env.tokens["reviewer"], "arguments": args}))
                process.stdin.close()
                self.assertTrue(held.wait(10), "worker did not reach pre-create pause")
                self.assertTrue(h.claim_absent(prop["proposal_id"]))
                clock["now"] = expires + timedelta(seconds=1)
                release.set()
                stdout, stderr = process.stdout.read(), process.stderr.read()
                process.wait(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            result = json.loads(stdout)
            self.assertTrue(result.get("isError"), result)
            self.assertIn("conflict", result["content"][0]["text"])
            self.assertTrue(h.claim_is_provisional_or_absent(prop["proposal_id"]))
            self.assertEqual(h.env.authority_backend.documents, {})
            with patch("palimpsest.opensearch_proposal_review._utcnow",
                       return_value=expires + timedelta(seconds=1)):
                fresh = run_worker("memory_proposal_decide", args)
            self.assertTrue(fresh.get("isError"), fresh)
            self.assertTrue(h.claim_is_provisional_or_absent(prop["proposal_id"]))
            self.assertEqual(h.env.authority_backend.documents, {})

            # Lost claim-create acknowledgement: the provisional claim may
            # exist but has no observed pre-expiry seal; a fresh process after
            # expiry must leave it unconfirmed and apply nothing.
            prop2 = h.submit("add", "Independent lost claim ack.",
                             "proc-after-submit", content="Synthetic process after fact.",
                             source="hermes-builtin:memory", category="general")
            preview2 = h.preview(prop2["proposal_id"])
            args2 = h.decision_args(prop2, preview2, "proc-after-decide")
            expires2 = _expires(preview2)
            original2 = h.env.candidate_backend._request
            lost = {"done": False}

            def lose_ack(method, path, body=None, **kw):
                response = original2(method, path, body, **kw)
                if not lost["done"] and claim_create(method, path, body):
                    lost["done"] = True
                    raise RuntimeError("decision claim acknowledgement lost")
                return response

            with patch.object(h.env.candidate_backend, "_request", side_effect=lose_ack):
                process = subprocess.Popen(
                    [sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                stdout, stderr = process.communicate(json.dumps({
                    "url": url, "tool": "memory_proposal_decide",
                    "token": h.env.tokens["reviewer"], "arguments": args2}), timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            result2 = json.loads(stdout)
            self.assertTrue(result2.get("isError"), result2)
            self.assertTrue(lost["done"])
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertTrue(h.claim_is_provisional_or_absent(prop2["proposal_id"]))
            with patch("palimpsest.opensearch_proposal_review._utcnow",
                       return_value=expires2 + timedelta(seconds=1)):
                fresh2 = run_worker("memory_proposal_decide", args2)
            self.assertTrue(fresh2.get("isError"), fresh2)
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(len(h.env.authority_backend.documents), 0)
            self.assertEqual(len([e for e in h.decide_events()
                                  if e["outcome"] == "confirmed"]), 0)

            # Lost seal acknowledgement after the pre-expiry observation: the
            # irrevocable sealed decision is persisted and a fresh process after
            # expiry completes it exactly once.
            prop3 = h.submit("add", "Independent lost seal ack.",
                             "proc-seal-submit", content="Synthetic process seal fact.",
                             source="hermes-builtin:memory", category="general")
            preview3 = h.preview(prop3["proposal_id"])
            args3 = h.decision_args(prop3, preview3, "proc-seal-decide")
            expires3 = _expires(preview3)
            original_update = h.env.aggregate.update
            lost_seal = {"done": False}

            def lose_seal_ack(*a, **kw):
                response = original_update(*a, **kw)
                if (not lost_seal["done"]
                        and str(kw.get("request_id", "")).startswith("proposal-claim-proof:")):
                    lost_seal["done"] = True
                    raise RuntimeError("seal acknowledgement lost")
                return response

            with patch.object(h.env.aggregate, "update", side_effect=lose_seal_ack):
                process = subprocess.Popen(
                    [sys.executable, "-c", WORKER], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                stdout, stderr = process.communicate(json.dumps({
                    "url": url, "tool": "memory_proposal_decide",
                    "token": h.env.tokens["reviewer"], "arguments": args3}), timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            result3 = json.loads(stdout)
            self.assertTrue(result3.get("isError"), result3)
            self.assertTrue(lost_seal["done"])
            self.assertEqual(h.env.authority_backend.documents, {})
            self.assertEqual(h.claim(prop3["proposal_id"])["revision"], 2)
            self.assertTrue(h.claim(prop3["proposal_id"])["payload"]["commit_boundary_proof"])
            with patch("palimpsest.opensearch_proposal_review._utcnow",
                       return_value=expires3 + timedelta(seconds=1)):
                recovered = run_worker("memory_proposal_decide", args3)
            self.assertFalse(recovered.get("isError"), recovered)
            payload = recovered.get("structuredContent") or json.loads(
                recovered["content"][0]["text"])
            self.assertEqual((payload["status"], payload["revision"]), ("approved", 1))
            self.assertEqual(len(h.env.authority_backend.documents), 1)
            self.assertEqual(len([e for e in h.decide_events()
                                  if e["outcome"] == "confirmed"]), 1)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()


if __name__ == "__main__":
    unittest.main()
