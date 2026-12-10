"""The shipped gateway capture consumer against the authenticated candidate surface.

The consumer validates an attested completion envelope (exact admitted bytes,
both committed transcript rows, confirmed final-text delivery), reads the
profile writer's explicit consent back from the authority, and enqueues exactly
one pending candidate through ``candidate_capture_automatic``. These tests drive
the real registered MCP tools over authenticated ASGI with in-memory backends and
trap ``sqlite3.connect`` so no hidden local store can absorb a failed write.
"""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from starlette.testclient import TestClient

from adapters.opensearch_authority_mcp import create_authority_app
from adapters.opensearch_credential_integration import OpenSearchAuthorityCredentialAdapter
from palimpsest.opensearch_aggregate import OpenSearchAggregate
from palimpsest.opensearch_authority import OpenSearchAuthority
from palimpsest.opensearch_candidates import OpenSearchCandidateService
from palimpsest.security import AuthenticationError, Principal
from tests.test_hermes_turn_capture import load_provider
from tests.test_opensearch_aggregate import Fixture
from tests.test_opensearch_authority import Embeddings, OpenSearchFixture


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class GatewayCaptureTests(unittest.TestCase):
    profile = "owner-profile"
    writer = "writer-one"

    def setUp(self):
        module = load_provider()
        self.module = module
        backend = Fixture()
        self.aggregate = OpenSearchAggregate(backend, "synthetic", "candidate-mcp-test")
        self.aggregate.initialize()
        self.service = OpenSearchCandidateService(self.aggregate)
        self.authority = OpenSearchAuthority(OpenSearchFixture(), Embeddings(),
                                             "synthetic", "candidate-mcp-test")
        self.authority.initialize()
        app = create_authority_app(self.authority, OpenSearchAuthorityCredentialAdapter(self.registry()),
                                   candidate_service=self.service)
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("no SQLite fallback")))
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:15301",
                                                   client=("127.0.0.1", 12345)))
        self.tools = []
        self.enabled = True
        self.generation = 0
        self.text = "Remember that I prefer café."
        self.reply = "Noted: café it is."

    def registry(self):
        writer = self.writer

        class Registry:
            namespace, workspace = "synthetic", "candidate-mcp-test"

            def authenticate(self, token, workspace=None):
                identities = {"w" * 32: (writer, "read-write"),
                              "b" * 32: ("writer-two", "read-write")}
                if workspace != "candidate-mcp-test" or token not in identities:
                    raise AuthenticationError("unauthorized")
                actor, role = identities[token]
                return Principal(actor, "agent", "deployment", "candidate-mcp-test", role, "synthetic")

        return Registry()

    def rpc(self, tool, arguments, token="w"):
        self.tools.append(tool)
        result = self.client.post(
            "/mcp", headers={"Accept": "application/json, text/event-stream",
                             "Authorization": "Bearer " + token * 32},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": tool, "arguments": arguments}}).json()["result"]
        if result.get("isError"):
            raise RuntimeError(result["content"][0]["text"])
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    def consent(self, version, *, token="w", state="active", retention="durable", denied=()):
        return self.rpc("capture_consent_set", {
            "state": state, "denied_categories": list(denied), "retention": retention,
            "existing_history": "retain", "source": "operator consent form",
            "expected_version": version}, token)

    def capture(self, **overrides):
        settings = {"enabled": self.enabled, "generation": lambda: self.generation}
        settings.update(overrides.pop("registration", {}))
        return self.module.GatewayTurnCapture(
            self.rpc, profile_id=self.profile, owner_actor=self.writer,
            namespace="synthetic", workspace="candidate-mcp-test", **settings)

    def completion(self, **overrides):
        module = self.module
        receipt = module.GatewayReceiptV1(1, "telegram", "sender", "chat", "message-1", 42,
                                          _sha(self.text))
        evidence = module.GatewayCommitEvidence("session-1", "row-user", "row-assistant",
                                                _sha(self.text), _sha(self.reply), True)
        values = {"version": 1, "profile_id": self.profile, "admission_id": "admission-1",
                  "receipt": receipt, "evidence": evidence, "original_input": self.text,
                  "assistant_output": self.reply, "delivery_confirmed": True}
        values.update(overrides)
        if "text" in values:
            text = values.pop("text")
            values["original_input"] = text
            values["receipt"] = replace(values["receipt"], text_sha256=_sha(text))
            values["evidence"] = replace(values["evidence"], user_text_sha256=_sha(text))
        return module.GatewayCompletionV1(**values)

    def rows(self, prefix):
        return {key: doc["_source"] for key, doc in self.aggregate.backend.docs.items()
                if doc["_source"]["resource_id"].startswith(prefix)}

    def test_envelope_is_default_off_and_opt_in_is_registration_bound(self):
        self.enabled = False
        refused = self.capture()(self.completion())
        self.assertEqual(refused["status"], "refused")
        self.assertIn("not enabled", refused["reason"])
        self.assertEqual(self.tools, [])

        self.enabled = True
        capture = self.capture()
        self.generation = 1  # provider re-registered or rebound
        refused = capture(self.completion())
        self.assertEqual(refused["status"], "refused")
        self.assertIn("stale", refused["reason"])
        self.assertEqual(self.tools, [])
        self.assertEqual(self.rows("turn-"), {})

    def test_capture_requires_a_real_explicit_grant_before_any_write(self):
        capture = self.capture()
        # No receipt at all: the legacy version-zero default is not explicit.
        refused = capture(self.completion(admission_id="no-consent"))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("explicit durable capture consent", refused["reason"])
        self.assertEqual(self.tools, ["capture_consent_inspect"])

        # A grant written for another writer is not this profile's grant.
        self.consent(0, token="b")
        refused = capture(self.completion(admission_id="other-writer"))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("explicit durable capture consent", refused["reason"])

        paused = self.consent(0, state="paused")
        self.assertEqual(paused["state"], "paused")
        refused = capture(self.completion(admission_id="paused"))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("explicit durable capture consent", refused["reason"])

        active = self.consent(paused["version"])
        self.assertEqual((active["version"], active["state"]), (paused["version"] + 1, "active"))
        denied = self.consent(active["version"], denied=["personal"])
        refused = capture(self.completion(admission_id="denied"))
        self.assertEqual(refused["status"], "refused")
        self.assertIn("explicit durable capture consent", refused["reason"])
        self.assertNotIn("candidate_capture_automatic", self.tools)
        self.assertEqual(self.rows("turn-"), {})
        self.assertEqual(self.rows("candidate-"), {})

    def test_shipped_consumer_writes_one_pending_candidate_under_exact_grant(self):
        granted = self.consent(0)
        self.assertEqual((granted["version"], granted["state"], granted["retention"]), (1, "active", "durable"))
        self.tools.clear()  # only the consumer's own calls are audited below
        result = self.capture()(self.completion())
        self.assertEqual(result["status"], "captured", result)
        self.assertEqual(self.tools, ["capture_consent_inspect", "candidate_capture_automatic"])
        candidates = self.rows("candidate-")
        self.assertEqual(len(candidates), 1)
        row = next(iter(candidates.values()))
        self.assertEqual(row["payload"]["content"], "I prefer café.")
        self.assertEqual(row["payload"]["owner_actor"], self.writer)
        self.assertEqual(row["payload"]["automatic_consent"], {"actor": self.writer, "version": 1})
        self.assertEqual([result["candidates"][0]], [row["resource_id"]])
        # The candidate is pending review, not recallable memory.
        self.assertEqual(row["status"], "pending")
        self.assertEqual(self.rows("memory-"), {})

    def test_exact_replay_returns_the_same_candidate_and_never_duplicates(self):
        self.consent(0)
        capture = self.capture()
        first = capture(self.completion())
        second = capture(self.completion())
        self.assertEqual((first["status"], second["status"]), ("captured", "replayed"))
        self.assertEqual(first["candidates"], second["candidates"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(len(self.rows("turn-")), 1)
        self.assertEqual(len(self.rows("candidate-")), 1)

        # A fresh consumer after restart is still one durable candidate.
        third = self.capture()(self.completion())
        self.assertEqual(third["status"], "captured")
        self.assertEqual(third["candidates"], first["candidates"])
        self.assertEqual(len(self.rows("turn-")), 1)
        self.assertEqual(len(self.rows("candidate-")), 1)

        # A distinct admission with identical text is a distinct turn.
        other = self.capture()(self.completion(admission_id="admission-2"))
        self.assertEqual(other["status"], "captured")
        self.assertNotEqual(other["candidates"], first["candidates"])
        self.assertEqual(len(self.rows("turn-")), 2)
        self.assertEqual(len(self.rows("candidate-")), 2)

    def test_same_admission_with_changed_bytes_is_refused_and_keeps_the_first(self):
        self.consent(0)
        first = self.capture()(self.completion())
        changed = self.capture()(self.completion(text="Remember that I prefer tea."))
        self.assertEqual(changed["status"], "refused")
        survivors = [row["resource_id"] for row in self.rows("candidate-").values()]
        self.assertEqual(survivors, list(first["candidates"]), changed)

    def test_partial_or_ambiguous_commit_evidence_is_never_captured(self):
        self.consent(0)
        self.tools.clear()
        capture = self.capture()
        base = self.completion()
        cases = {
            "user row only": replace(base, evidence=replace(base.evidence, committed=False)),
            "assistant role missing": replace(
                base, evidence=replace(base.evidence, assistant_row=base.evidence.user_row)),
            "assistant row is another reply": replace(
                base, evidence=replace(base.evidence, assistant_text_sha256=_sha("other reply"))),
            "user row is not the admitted text": replace(
                base, evidence=replace(base.evidence, user_text_sha256=_sha("Remember that I prefer tea."))),
            "delivery unconfirmed": replace(base, delivery_confirmed=False),
            "projection instead of input": replace(
                base, evidence=replace(base.evidence, committed=None)),
        }
        for label, completion in cases.items():
            with self.subTest(label=label):
                self.assertEqual(capture(completion)["status"], "refused")
        # Every refusal precedes the consent read: no authority write was attempted.
        self.assertEqual(self.tools, [])
        self.assertEqual(self.rows("candidate-"), {})
        self.assertEqual(self.rows("turn-"), {})

    def test_unsupported_paths_and_unbound_versions_are_refused(self):
        self.consent(0)
        capture = self.capture()
        base = self.completion()
        for label, completion in {
            "streaming": replace(base, streaming=True),
            "media": replace(base, media=True),
            "group": replace(base, group=True),
            "synthetic": replace(base, synthetic=True),
            "version two": replace(base, version=2),
            "other profile": replace(base, profile_id="another-profile"),
            "other platform": replace(base, receipt=replace(base.receipt, platform="discord")),
            "tampered digest": replace(base, receipt=replace(base.receipt, text_sha256="0" * 64)),
            # Padded/mutated bytes under the original receipt are refused: the
            # digest binds the exact admitted input, not a normalized variant.
            "padded text": replace(base, original_input=base.original_input + " "),
            "multiline text": self.completion(text="Remember that one.\nTwo."),
            "directive only": self.completion(text="Remember that   "),
        }.items():
            with self.subTest(label=label):
                self.assertEqual(capture(completion)["status"], "refused")
        self.assertEqual(self.rows("candidate-"), {})
        self.assertEqual(self.rows("turn-"), {})

    def test_revocation_between_inspect_and_enqueue_creates_no_candidate(self):
        self.consent(0)
        original = self.rpc

        def revoke_then_write(tool, arguments, token="w"):
            if tool == "candidate_capture_automatic":
                original("capture_consent_set", {
                    "state": "revoked", "denied_categories": [], "retention": "durable",
                    "existing_history": "retain", "source": "operator consent form",
                    "expected_version": 1})
            return original(tool, arguments, token)

        capture = self.module.GatewayTurnCapture(
            revoke_then_write, profile_id=self.profile, owner_actor=self.writer,
            namespace="synthetic", workspace="candidate-mcp-test", enabled=True)
        result = capture(self.completion())
        self.assertEqual(result["status"], "refused")
        self.assertEqual(self.rows("candidate-"), {})
        self.assertEqual(self.rows("turn-"), {})

    def test_consumer_exposes_no_manual_or_local_write_path(self):
        self.consent(0)
        self.capture()(self.completion())
        self.assertNotIn("candidate_capture", self.tools)
        self.assertFalse({"candidate_approve", "candidate_recover", "candidate_reject"} & set(self.tools))
        self.assertEqual(self.aggregate.backend.docs and
                         {doc["_source"]["resource_id"].split("-")[0]
                          for doc in self.aggregate.backend.docs.values()},
                         {"turn", "candidate", "consent"})
    def test_consumer_ships_in_the_deployed_plugin_and_stays_default_off(self):
        from tests.test_hermes_integration_layout import HERMES, ROOT, _STUB_HOST, _run

        script = _STUB_HOST + r"""
import json, sys, hashlib
sys.path.insert(0, sys.argv[1])
import hermes_deployed_plugin as plugin
calls = []
def write_rpc(tool, arguments):
    calls.append(tool)
    raise AssertionError('a disabled consumer must not call the authority')
text = 'Remember that I prefer café.'
digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
receipt = plugin.GatewayReceiptV1(1, 'telegram', 'sender', 'chat', 'message-1', 42, digest)
evidence = plugin.GatewayCommitEvidence('session-1', 'row-user', 'row-assistant', digest,
                                        hashlib.sha256(b'reply').hexdigest(), True)
completion = plugin.GatewayCompletionV1(1, 'owner-profile', 'admission-1', receipt, evidence,
                                        text, 'reply', delivery_confirmed=True)
consumer = plugin.GatewayTurnCapture(write_rpc, profile_id='owner-profile',
                                     owner_actor='writer-one', namespace='synthetic',
                                     workspace='candidate-mcp-test')
print(json.dumps({
    'status': consumer(completion)['status'], 'calls': calls,
    'module': plugin.GatewayTurnCapture.__module__,
    'integrations_loaded': any(name.startswith('integrations.hermes') for name in sys.modules),
}))
"""
        with tempfile.TemporaryDirectory(prefix="palimpsest-hermes-deployed-") as temporary:
            plugin = Path(temporary) / "hermes_deployed_plugin"
            plugin.mkdir()
            (plugin / "__init__.py").write_bytes((HERMES / "authority.py").read_bytes())
            (plugin / "hermes_authority_store.py").write_bytes(
                (HERMES / "authority_store.py").read_bytes())
            (plugin / "authority_client.py").write_bytes(
                (ROOT / "palimpsest" / "authority_client.py").read_bytes())
            for name in ("retrieval.py", "relationship_policy.py"):
                shutil.copyfile(ROOT / "palimpsest" / name, plugin / name)
            shutil.copyfile(ROOT / "palimpsest" / "redaction.py", plugin / "capture_redaction.py")
            check = _run(script, os.fspath(plugin.parent))
        self.assertEqual(check["status"], "refused")
        self.assertEqual(check["calls"], [])
        self.assertEqual(check["module"], "hermes_deployed_plugin")
        self.assertFalse(check["integrations_loaded"])


if __name__ == "__main__":
    unittest.main()
