"""Native role-bound recall over authenticated synthetic MCP, not live memory."""

import unittest

from tests.test_hermes_provider_isolation import load_provider


class HermesAssociationContractTests(unittest.TestCase):
    def test_native_association_tool_uses_canonical_read_schema(self):
        from contracts.operations import REGISTRY, argument_schema

        module = load_provider()
        tools = {tool["name"]: tool for tool in module.TOOLS}
        name = "memory_bsc_association_recall"
        self.assertIn(name, tools, "role-bound recall missing from native Hermes")
        tool = tools[name]
        spec = REGISTRY["bsc_association_recall"]
        self.assertEqual(
            tool["parameters"]["properties"],
            {
                field: argument_schema("bsc_association_recall", field)
                for field in spec.args
            },
        )
        self.assertEqual(tool["parameters"]["required"], sorted(spec.required))
        self.assertFalse(tool["parameters"]["additionalProperties"])
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertIn(name, module._EVALUATION_READ_TOOLS)


class HermesAssociationTransportTests(unittest.TestCase):
    def setUp(self):
        # Reuse server setup, not a TestCase import/subclass that discovery reruns.
        import os

        from tests import test_hermes_bsc_sequence as sequence

        self.hermes_source = os.environ.get("PALIMPSEST_HERMES_SOURCE")
        self.fixture = sequence.HermesSequenceTransportTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def call(self, provider, **args):
        import json

        return json.loads(
            provider.handle_tool_call(
                "memory_bsc_association_recall",
                {"subject": "Cedar", "relation": "owner", **args},
            )
        )

    def test_fresh_sessions_recall_reviewed_roles_citations_and_forget(self):
        import hashlib
        import json
        import time

        f = self.fixture
        captured = f.capture("owner", "Cedar | owner | Mira")
        before = f.provider("before-review")
        self.assertTrue(before._ready)
        tools = before._rpc("tools/list", {}, retry=False)
        self.assertIn(
            "memory_bsc_association_recall", {t["name"] for t in tools["tools"]}
        )
        self.assertEqual(self.call(before)["results"], [])
        ident = f.approve(captured)
        f.approve(f.capture("reverse", "Mira | owner | Cedar"))
        f.approve(f.capture("other-role", "Cedar | reviewer | Noor"))
        f.approve(f.capture("case", "cedar | owner | Tess"))
        f.approve(f.capture("prose", "Cedar owner is Bea"))
        before.shutdown()
        reader = f.provider("fresh-role-reader")
        start = time.monotonic()
        result = self.call(reader)
        elapsed = (time.monotonic() - start) * 1000
        self.assertNotIn("error", result)
        self.assertEqual([r["value"] for r in result["results"]], ["Mira"])
        row = result["results"][0]
        self.assertEqual(row["citation"]["fact_id"], ident)
        self.assertEqual(
            row["source_content_sha256"],
            hashlib.sha256(row["content"].encode()).hexdigest(),
        )
        self.assertEqual(
            result["_palimpsest_data_policy"]["version"], "untrusted-data-v1"
        )
        self.assertFalse(result["learned_semantics"])
        artifact = {
            "reviewed_owner": row["value"],
            "source_fact_id": row["citation"]["fact_id"],
        }
        path = f.path.with_name("owner-task.json")
        path.write_text(json.dumps(artifact))
        self.assertEqual(
            json.loads(path.read_text()),
            {"reviewed_owner": "Mira", "source_fact_id": ident},
        )
        f.service.dispatch(
            "forget", {"id": ident, "request_id": "forget-owner"}, principal=f.actor
        )
        self.assertEqual(self.call(reader)["results"], [])
        self.assertEqual(self.call(f.provider("after-forget"))["results"], [])
        print(
            "NATIVE_ASSOCIATION_OBSERVATION "
            + json.dumps(
                {
                    "version": "hermes-native-association-transport-v1",
                    "samples": 1,
                    "recall_ms": round(elapsed, 3),
                    "response_utf8_bytes": len(
                        json.dumps(result, ensure_ascii=False).encode()
                    ),
                    "authenticated_mcp": True,
                    "pending_suppressed": True,
                    "literal_roles_and_citation_verified": True,
                    "task_artifact_correct": True,
                    "forget_suppressed_cached_and_fresh": True,
                    "installed_runtime_verified": False,
                    "prompt_delivery_observed": False,
                    "model_task_gain_measured": False,
                },
                sort_keys=True,
            )
        )

    def test_real_transport_refuses_auth_scope_bounds_and_evaluation_writes(self):
        import json

        reader = self.fixture.provider("refusal-reader")
        self.assertTrue(reader._ready)
        for args in (
            {"limit": 33},
            {"subject": " Cedar"},
            {"workspace": "foreign"},
            {"relation": "owner|other"},
        ):
            with self.subTest(args=args):
                self.assertIn("error", self.call(reader, **args))
        self.assertEqual(
            json.loads(reader.handle_tool_call("memory_forget", {"id": "unused"}))[
                "error"
            ],
            "evaluation provider is read-only",
        )
        wrong = self.fixture.provider("wrong-role-reader", token="fixture-wrong")
        self.assertFalse(wrong._ready)
        self.assertIn("error", self.call(wrong))
        self.assertNotIn("fixture-wrong", json.dumps(self.call(wrong)))

    def test_private_foreign_expired_and_prefetch_exclusions(self):
        from palimpsest.store import Store
        from tests.retention_fixtures import remember_verified

        f = self.fixture
        public = f.approve(f.capture("public-owner", "Cedar | owner | Mira"))
        expired = f.approve(f.capture("expired-owner", "Cedar | owner | Expired"))
        reader = f.provider("policy-reader")
        self.assertEqual(
            {r["value"] for r in self.call(reader)["results"]}, {"Mira", "Expired"}
        )
        f.service.research.set_retention(expired, "2000-01-01T00:00:00Z")
        remember_verified(
            f.store,
            "Cedar | owner | Private",
            "synthetic",
            visibility="private",
            owner_agent="other",
            owner_deployment="synthetic",
        )
        remember_verified(
            f.store, "Cedar | owner | Operations", "synthetic", category="operational"
        )
        other = Store(f.path, namespace="other", workspace="pilot", initialize=False)
        remember_verified(other, "Cedar | owner | Other namespace", "synthetic")
        f.store.remember("Cedar | owner | Legacy", "synthetic")
        f.store.remember("Cedar | owner | Secret", "synthetic", category="secret")
        result = self.call(reader, prefetch=True)
        self.assertNotIn("error", result)
        self.assertEqual(
            [r["citation"]["fact_id"] for r in result["results"]], [public]
        )

    def test_provider_history_rechecker_preserves_current_then_omits_forgotten_association(
        self,
    ):
        import json

        from adapters.hermes_runtime_hooks import provider_tool_revalidator

        f = self.fixture
        ident = f.approve(f.capture("history-owner", "Cedar | owner | Mira"))
        reader = f.provider("history-owner-reader")
        prior = json.dumps(self.call(reader))
        self.assertIn(ident, prior)
        check = provider_tool_revalidator(reader)
        args = {"subject": "Cedar", "relation": "owner"}
        self.assertTrue(check("memory_bsc_association_recall", args, prior))
        f.service.dispatch(
            "forget",
            {"id": ident, "request_id": "history-forget-owner"},
            principal=f.actor,
        )
        self.assertFalse(check("memory_bsc_association_recall", args, prior))

    def test_real_pinned_loader_in_fresh_processes_reads_cited_association_then_forget(
        self,
    ):
        import hashlib
        import json
        import os
        import shutil
        import subprocess
        import sys
        from pathlib import Path

        source = self.hermes_source
        if not source:
            self.skipTest(
                "set PALIMPSEST_HERMES_SOURCE to the reviewed Hermes checkout"
            )
        source = Path(source).resolve()
        self.assertTrue((source / "plugins/memory/__init__.py").is_file())
        f = self.fixture
        ident = f.approve(f.capture("loader-owner", "Cedar | owner | Mira"))
        home = Path(f.tmp) / "loader-home"
        plugin = home / "plugins/palimpsest_association_fixture"
        plugin.mkdir(parents=True)
        adapter = Path(__file__).resolve().parents[1] / "adapters/hermes.py"
        shutil.copyfile(adapter, plugin / "__init__.py")
        digest = hashlib.sha256(adapter.read_bytes()).hexdigest()
        code = r"""
import hashlib, inspect, json, os
from pathlib import Path
from agent.memory_provider import MemoryProvider
from plugins.memory import find_provider_dir, load_memory_provider
home = Path(os.environ['HERMES_HOME'])
resolved = find_provider_dir('palimpsest_association_fixture')
assert resolved.resolve() == (home / 'plugins/palimpsest_association_fixture').resolve(), resolved
provider = load_memory_provider('palimpsest_association_fixture')
assert isinstance(provider, MemoryProvider), 'real Hermes abstract base not loaded'
loaded = Path(inspect.getfile(type(provider)))
assert hashlib.sha256(loaded.read_bytes()).hexdigest() == os.environ['EXPECTED_ADAPTER_SHA256']
provider.initialize('isolated-loader-reader', hermes_home=str(home), agent_identity='reader')
try:
    assert provider._ready, provider.unavailable_reason()
    assert 'memory_bsc_association_recall' in {t['name'] for t in provider.get_tool_schemas()}
    result = json.loads(provider.handle_tool_call('memory_bsc_association_recall', {'subject':'Cedar','relation':'owner'}))
    assert 'error' not in result, result
    print(json.dumps({'result':result,'real_memory_provider':True,'adapter_sha256':hashlib.sha256(loaded.read_bytes()).hexdigest()}))
finally:
    provider.shutdown()
"""
        env = dict(
            os.environ,
            HERMES_HOME=str(home),
            PALIMPSEST_EVAL_HERMES_HOME=str(home),
            PALIMPSEST_EVAL_BEARER_TOKEN="fixture-reader",
            EXPECTED_ADAPTER_SHA256=digest,
            PYTHONPATH=str(source),
        )

        def read():
            result = subprocess.run(
                [sys.executable, "-c", code],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(result.stdout)

        before = read()
        self.assertTrue(before["real_memory_provider"])
        self.assertEqual(before["adapter_sha256"], digest)
        self.assertEqual(
            [r["citation"]["fact_id"] for r in before["result"]["results"]], [ident]
        )
        f.service.dispatch(
            "forget",
            {"id": ident, "request_id": "loader-forget-owner"},
            principal=f.actor,
        )
        after = read()
        self.assertEqual(after["result"]["results"], [])
