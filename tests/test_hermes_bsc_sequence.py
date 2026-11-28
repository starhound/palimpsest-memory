"""Native Hermes BSC tools, synthetic scoped memory over real MCP HTTP."""

import unittest

from tests.test_hermes_provider_isolation import load_provider


class HermesSequenceContractTests(unittest.TestCase):
    def test_native_sequence_tool_uses_canonical_read_schema(self):
        from contracts.operations import REGISTRY, argument_schema

        module = load_provider()
        tools = {tool["name"]: tool for tool in module.TOOLS}
        name = "memory_bsc_sequence_recall"
        self.assertTrue(
            name in tools, "accepted sequence recall is missing from native Hermes"
        )
        tool = tools[name]
        spec = REGISTRY["bsc_sequence_recall"]
        self.assertEqual(
            tool["parameters"]["properties"],
            {
                field: argument_schema("bsc_sequence_recall", field)
                for field in spec.args
            },
        )
        self.assertEqual(tool["parameters"]["required"], sorted(spec.required))
        self.assertFalse(tool["parameters"]["additionalProperties"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertIn(name, module._EVALUATION_READ_TOOLS)


class HermesSequenceTransportTests(unittest.TestCase):
    def setUp(self):
        import os
        import socket
        import tempfile
        import threading
        from contextlib import ExitStack
        from pathlib import Path
        from unittest.mock import patch

        import uvicorn

        from adapters import palimpsest_mcp as mcp
        from adapters import palimpsest_mcp_http as transport
        from palimpsest.identity import Identity
        from palimpsest.service import Service
        from palimpsest.store import Store

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PALIMPSEST_", "REMOTE_GPU_", "LANGFUSE_"))
        }
        clean.update(
            PALIMPSEST_EMBEDDING_ENABLED="0",
            PALIMPSEST_MEMORY_BACKEND="deterministic",
            LANGFUSE_ENABLED="0",
        )
        self.stack.enter_context(patch.dict(os.environ, clean, clear=True))
        self.tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(self.tmp) / "memory.db"
        self.store = Store(self.path, namespace="native-sequence", workspace="pilot")
        self.service = Service(self.store, require_principal=True)
        self.actor = Identity("reviewer", "synthetic", "pilot")
        self.service.security.provision(
            "reader", "synthetic", "pilot", "agent", token="fixture-reader"
        )
        self.stack.enter_context(patch.object(mcp, "_service", None))
        self.stack.enter_context(patch.object(mcp.mcp, "_session_manager", None))
        self.stack.enter_context(
            patch.object(mcp.mcp.settings, "stateless_http", False)
        )
        self.stack.enter_context(patch.object(mcp.mcp.settings, "json_response", False))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.stack.callback(sock.close)
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        self.server = uvicorn.Server(
            uvicorn.Config(
                transport.create_app(self.service), log_level="critical", lifespan="on"
            )
        )
        self.errors = []

        def run():
            try:
                self.server.run(sockets=[sock])
            except BaseException as exc:
                self.errors.append(exc)

        self.thread = threading.Thread(target=run)
        self.thread.start()
        self.addCleanup(self.stop)
        import time

        deadline = time.monotonic() + 10
        while (
            not self.server.started
            and time.monotonic() < deadline
            and self.thread.is_alive()
        ):
            time.sleep(0.01)
        self.assertTrue(self.server.started, self.errors)
        vals = {
            "HERMES_HOME": self.tmp,
            "AGENT_IDENTITY": "reader",
            "NAMESPACE": "native-sequence",
            "WORKSPACE": "pilot",
            "BASE_URL": self.base,
            "DATABASE": str(self.path),
            "MODE": "canary",
            "READ_ONLY": "1",
        }
        self.stack.enter_context(
            patch.dict(os.environ, {"PALIMPSEST_EVAL_" + k: v for k, v in vals.items()})
        )
        self.module = load_provider()

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)
        self.assertFalse(self.thread.is_alive(), "fixture server did not stop")
        self.assertEqual(self.errors, [], "fixture server raised")

    def provider(self, session, token="fixture-reader"):
        provider = self.module.PalimpsestProvider(
            {"eval_bearer_token": token, "timeout": 5}
        )
        provider.initialize(session, hermes_home=self.tmp, agent_identity="reader")
        self.addCleanup(provider.shutdown)
        return provider

    def call(self, provider, **args):
        import json

        return json.loads(
            provider.handle_tool_call(
                "memory_bsc_sequence_recall", {"episode": "Cedar", **args}
            )
        )

    def capture(self, turn, content):
        return self.service.dispatch(
            "ingest_turn",
            {
                "conversation_id": "fixture",
                "session_id": "session-A",
                "turn_id": turn,
                "content": "Remember that " + content,
                "request_id": "capture-" + turn,
            },
            principal=self.actor,
        )

    def approve(self, receipt):
        return self.service.dispatch(
            "candidate_approve",
            {
                "id": receipt["candidate_id"],
                "source": "synthetic:separate-review",
                "request_id": "approve-" + receipt["candidate_id"],
            },
            principal=self.actor,
        )["memory_id"]

    def test_fresh_native_sessions_recall_reviewed_citations_then_forget(self):
        import hashlib
        import json

        captured = self.capture(
            "next",
            "Cedar | step:1 | Next action stage_smoke; owner Nia; status pending",
        )
        first = self.provider("session-A")
        self.assertTrue(first._ready, first.unavailable_reason())
        listed = first._rpc("tools/list", {}, retry=False)
        self.assertIn(
            "memory_bsc_sequence_recall", {t["name"] for t in listed["tools"]}
        )
        self.assertEqual(self.call(first)["results"], [], "pending source was promoted")
        ident = self.approve(captured)
        first.shutdown()
        second = self.provider("session-B")
        import time

        start = time.monotonic()
        result = self.call(second)
        recall_ms = (time.monotonic() - start) * 1000
        self.assertNotIn("error", result)
        self.assertEqual([r["position"] for r in result["results"]], [1])
        row = result["results"][0]
        self.assertEqual(row["citation"]["fact_id"], ident)
        self.assertEqual(
            row["source_content_sha256"],
            hashlib.sha256(row["content"].encode()).hexdigest(),
        )
        self.assertEqual(
            result["_palimpsest_data_policy"]["version"], "untrusted-data-v1"
        )
        self.assertFalse(result["complete_sequence"])
        # Actual task artifact readback; deterministic parsing, no model-gain claim.
        artifact = {
            "next_action": row["value"].split(";", 1)[0].removeprefix("Next action ")
        }
        path = self.path.with_name("task.json")
        path.write_text(json.dumps(artifact))
        self.assertEqual(json.loads(path.read_text()), {"next_action": "stage_smoke"})
        self.service.dispatch(
            "forget",
            {"id": ident, "request_id": "fixture-forget"},
            principal=self.actor,
        )
        self.assertEqual(self.call(second)["results"], [])
        third = self.provider("session-C")
        self.assertEqual(self.call(third)["results"], [])
        print(
            "NATIVE_SEQUENCE_OBSERVATION "
            + json.dumps(
                {
                    "version": "hermes-native-sequence-transport-v1",
                    "records": 1,
                    "fresh_sessions": 3,
                    "pending_suppressed": True,
                    "source_citation_verified": True,
                    "task_artifact_correct": True,
                    "forget_suppressed_cached_and_fresh": True,
                    "recall_ms": round(recall_ms, 3),
                    "response_utf8_bytes": len(
                        json.dumps(result, ensure_ascii=False).encode()
                    ),
                    "samples": 1,
                    "model_task_gain_measured": False,
                    "prompt_delivery_observed": False,
                },
                sort_keys=True,
            )
        )

    def test_real_transport_refuses_auth_bounds_scope_and_evaluation_writes(self):
        import json

        reader = self.provider("session-B")
        self.assertTrue(reader._ready)
        self.assertIn("error", self.call(reader, limit=33))
        self.assertIn("error", self.call(reader, workspace="foreign"))
        self.assertEqual(
            json.loads(reader.handle_tool_call("memory_forget", {"id": "unused"}))[
                "error"
            ],
            "evaluation provider is read-only",
        )
        wrong = self.provider("wrong", token="fixture-wrong")
        self.assertFalse(wrong._ready)
        self.assertIn("error", self.call(wrong))
        self.assertNotIn("fixture-wrong", json.dumps(self.call(wrong)))

    def test_private_foreign_and_expired_sources_do_not_join_public_sequence(self):
        public = self.approve(
            self.capture("public", "Cedar | step:0 | Public evidence")
        )
        foreign = self.approve(
            self.capture("expired", "Cedar | step:2 | Expired evidence")
        )
        self.service.research.set_retention(foreign, "2000-01-01T00:00:00Z")
        from tests.retention_fixtures import remember_verified

        remember_verified(
            self.store,
            "Cedar | step:3 | Private evidence",
            "synthetic",
            visibility="private",
            owner_agent="other",
            owner_deployment="synthetic",
        )
        from palimpsest.store import Store

        other = Store(self.path, namespace="other", workspace="pilot", initialize=False)
        remember_verified(other, "Cedar | step:4 | Other namespace", "synthetic")
        reader = self.provider("session-B")
        result = self.call(reader)
        self.assertNotIn("error", result)
        self.assertEqual(
            [r["citation"]["fact_id"] for r in result["results"]], [public]
        )
