"""Consume Hermes' committed-turn capture contract without exporting the turn."""
import base64
import hashlib
import unittest
from unittest import mock

from tests.test_hermes_turn_capture import load_provider


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CommittedTurnCaptureTests(unittest.TestCase):
    def setUp(self):
        self.module = load_provider()
        self.provider = self.module.PalimpsestProvider()
        self.provider._profile_id = "profile"
        self.provider._owner_actor = "writer"
        self.provider._namespace = "ns"
        self.provider._workspace = "ws"
        self.provider._write_rpc = mock.Mock(side_effect=self.rpc)
        self.provider._capture_generation = 4
        self.provider._committed_confirmed = {}

    def rpc(self, tool, arguments):
        if tool == "capture_consent_inspect":
            return {"policy_version": "capture-consent-v1", "explicit": True, "state": "active",
                    "retention": "durable", "denied_categories": [], "actor": "writer",
                    "namespace": "ns", "workspace": "ws", "version": 1}
        return {"candidates": [{"id": "candidate-1"}]}

    def envelope(self, **changes):
        text = "remember that I prefer tea."
        assistant = "Noted."
        envelope = {
            "schema": "hermes.committed_turn.v1", "replay_id": "replay-1", "generation": 4,
            "profile": "profile", "surface": "cli", "request_id": "request-1",
            "input_b64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            "input_sha256": digest(text), "assistant_text": assistant,
            "assistant_sha256": digest(assistant), "user_row_id": 1, "assistant_row_id": 2,
            "delivery": {"confirmed": True},
        }
        return {**envelope, **changes}

    def writes(self):
        return [call for call in self.provider._write_rpc.call_args_list
                if call.args[0] == "candidate_capture_automatic"]

    def test_committed_turn_writes_one_digest_bound_fact(self):
        self.assertEqual(self.provider.on_committed_turn(self.envelope()),
                         {"accepted": True, "replay_id": "replay-1"})
        writes = self.writes()
        self.assertEqual(len(writes), 1)
        arguments = writes[0].args[1]
        self.assertEqual(set(arguments), {"turn_id", "content", "facts", "request_id",
                                          "expected_consent_actor", "expected_consent_version"})
        self.assertTrue(arguments["content"].startswith("hermes-committed-turn-sha256:"))
        self.assertTrue(arguments["turn_id"].startswith("hermes-committed-turn-sha256:"))
        self.assertEqual(arguments["facts"], ["I prefer tea."])
        self.assertEqual(arguments["expected_consent_actor"], "writer")
        self.assertEqual(arguments["expected_consent_version"], 1)
        self.assertNotIn("I prefer tea.", arguments["content"])
        self.assertNotIn("Noted.", repr(arguments))

    def test_exact_replay_does_not_write_twice(self):
        envelope = self.envelope()
        self.provider.on_committed_turn(envelope)
        self.assertEqual(self.provider.on_committed_turn(envelope),
                         {"accepted": True, "replay_id": "replay-1"})
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.provider._write_rpc.call_count, 2)

    def test_changed_replay_and_stale_generation_refuse(self):
        envelope = self.envelope()
        self.provider.on_committed_turn(envelope)
        changed = self.envelope(assistant_text="Different", assistant_sha256=digest("Different"))
        self.assertIsNone(self.provider.on_committed_turn(changed))
        self.provider._capture_generation += 1
        self.assertIsNone(self.provider.on_committed_turn(envelope))
        self.assertEqual(len(self.writes()), 1)

    def test_contract_object_surface_is_accepted(self):
        class ContractEnvelope:
            def __init__(self, payload):
                self._payload = payload

            def as_dict(self):
                return self._payload

        self.assertEqual(self.provider.on_committed_turn(ContractEnvelope(self.envelope())),
                         {"accepted": True, "replay_id": "replay-1"})
        self.assertEqual(len(self.writes()), 1)

    def test_invalid_envelopes_refuse_without_any_write(self):
        for change in ({"schema": "other"}, {"input_b64": "%%%"},
                       {"input_sha256": "0" * 64}, {"assistant_sha256": "0" * 64},
                       {"user_row_id": 0}, {"assistant_row_id": 1}, {"assistant_row_id": 1},
                       {"profile": "other"}, {"request_id": ""}, {"surface": "tui"},
                       {"surface": "api_server"}, {"delivery": {"confirmed": False}},
                       {"generation": 3}, {"replay_id": ""}, {"input_b64": None}):
            with self.subTest(change=change):
                self.provider._write_rpc.reset_mock()
                self.assertIsNone(self.provider.on_committed_turn(self.envelope(**change)))
                self.provider._write_rpc.assert_not_called()

    def test_consent_denial_and_scope_drift_refuse_without_capture(self):
        for policy in ({"policy_version": "capture-consent-v1", "explicit": False},
                       {"policy_version": "capture-consent-v1", "explicit": True, "state": "paused",
                        "retention": "durable", "denied_categories": []},
                       {"policy_version": "capture-consent-v1", "explicit": True, "state": "active",
                        "retention": "durable", "denied_categories": ["private"]},
                       {"policy_version": "capture-consent-v1", "explicit": True, "state": "active",
                        "retention": "durable", "denied_categories": [], "actor": "someone-else",
                        "namespace": "ns", "workspace": "ws", "version": 1},
                       {"policy_version": "capture-consent-v1", "explicit": True, "state": "active",
                        "retention": "durable", "denied_categories": [], "actor": "writer",
                        "namespace": "other", "workspace": "ws", "version": 1}):
            with self.subTest(policy=policy):
                self.provider._write_rpc.reset_mock()
                self.provider._write_rpc.side_effect = lambda tool, arguments, policy=policy: policy
                self.assertIsNone(self.provider.on_committed_turn(self.envelope()))
                self.assertEqual([call.args[0] for call in self.provider._write_rpc.call_args_list],
                                 ["capture_consent_inspect"])
                self.provider._write_rpc.side_effect = self.rpc

    def test_unconfirmed_authority_write_is_not_accepted(self):
        self.provider._write_rpc.side_effect = lambda tool, arguments: (
            {"policy_version": "capture-consent-v1", "explicit": True, "state": "active",
             "retention": "durable", "denied_categories": [], "actor": "writer",
             "namespace": "ns", "workspace": "ws", "version": 1}
            if tool == "capture_consent_inspect" else {"candidates": []})
        self.assertIsNone(self.provider.on_committed_turn(self.envelope()))
        self.assertEqual(self.provider._committed_confirmed, {})

    def test_sensitive_text_and_non_directive_input_refuse(self):
        for text in ("remember that my key is [redacted]", "deploy the service"):
            with self.subTest(text=text):
                self.provider._write_rpc.reset_mock()
                envelope = self.envelope(input_b64=base64.b64encode(text.encode()).decode(),
                                         input_sha256=digest(text))
                self.assertIsNone(self.provider.on_committed_turn(envelope))
                self.provider._write_rpc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
