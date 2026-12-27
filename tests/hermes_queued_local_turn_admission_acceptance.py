"""Queued local-session admission remains host-owned and revocable."""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

for _extra in filter(None, os.environ.get('PALIMPSEST_ADMISSION_SITE', '').split(os.pathsep)):
    if _extra not in sys.path:
        sys.path.append(_extra)

from gateway.config import Platform
from gateway.session_contract import SessionRef
from gateway.session_authority import LiveSession
import gateway.local_turn_admission as local_turn_admission
from tui_gateway.ws import WSTransport


class QueuedLocalAdmission(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.sock = SimpleNamespace()
        self.transport = WSTransport(self.sock, self.loop, auth_identity={
            "user_id": "synthetic-owner", "provider": "basic", "issuer": "https://id.invalid"})
        self.source = SimpleNamespace(platform=Platform.LOCAL, user_id="synthetic-owner")
        self.live = LiveSession(self.source, "route")
        self.authority = SimpleNamespace(profile_id="/tmp/synthetic-profile", sessions={"session-1": self.live})
        self.ref = SessionRef(self.authority.profile_id, "session-1")
        self.row = {"principal_id": "synthetic-principal", "request_id": "request-1",
                    "admission_id": "admission-1", "payload": {"text": "synthetic prompt"}}
        self.agent = SimpleNamespace()
        self.enterContext(patch("hermes_cli.web_session_sockets.admission_of", return_value="browser-generation"))
        self.enterContext(patch("hermes_cli.webapp_sign_in.is_current", return_value=True))

    def tearDown(self):
        self.loop.close()

    def admit(self, *, live=True):
        self.authority.sessions["session-1"] = self.live if live else LiveSession(self.source, "new-route")
        return local_turn_admission.bind_for_agent(self.agent)

    def test_queued_visible_local_dm_binds_verified_browser_ticket_only_for_its_turn(self):
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with patch("hermes_cli.web_session_sockets.admission_of", return_value="browser-generation"), \
                patch("hermes_cli.webapp_sign_in.is_current", return_value=True):
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                admitted = self.admit()
                self.assertTrue(admitted.current())
                self.assertEqual(admitted.provider, "basic")
                self.assertEqual(admitted.user_id, "synthetic-owner")
                local_turn_admission.release_for_agent(self.agent, admitted)
                self.assertFalse(admitted.current())

    def test_credential_rotation_or_session_replacement_revokes_queued_turn(self):
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with patch("hermes_cli.web_session_sockets.admission_of", return_value="browser-generation"), \
                patch("hermes_cli.webapp_sign_in.is_current", return_value=False):
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                refused = self.admit()
                self.assertEqual(refused.reason, "credential_not_current")

        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   "request-2", self.row["admission_id"], self.transport)
        self.row["request_id"] = "request-2"
        with patch("hermes_cli.web_session_sockets.admission_of", return_value="browser-generation"), \
                patch("hermes_cli.webapp_sign_in.is_current", return_value=True):
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                admitted = self.admit()
                self.authority.sessions["session-1"] = LiveSession(self.source, "replacement")
                self.assertFalse(admitted.current())

    def test_dashboard_relay_requires_the_gateway_verified_login_lease(self):
        identity = {"user_id": "synthetic-owner", "provider": "local", "native_bootstrap": True,
                    "relayed_login": True, "profile_id": self.authority.profile_id,
                    "instance_id": "synthetic-instance", "relay_login_ref": "unverified"}
        self.transport.auth_identity = identity
        try:
            from gateway.relayed_login import REGISTRY
        except ImportError:
            # The base-only patch has no relay proof channel and must keep chat admission closed.
            local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                       self.row["request_id"], self.row["admission_id"], self.transport)
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                self.assertEqual(self.admit().reason, "local_submit_not_private")
            return

        _, record = REGISTRY.register(provider="basic", issuer="https://id.invalid", user_id="synthetic-owner",
                                      subject="synthetic-owner", profile_id=self.authority.profile_id,
                                      instance_id="synthetic-instance")
        identity["relay_login_ref"] = record.ref
        try:
            local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                       self.row["request_id"], self.row["admission_id"], self.transport)
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                admitted = self.admit()
                self.assertTrue(admitted.current())
                self.assertEqual((admitted.provider, admitted.user_id), ("basic", "synthetic-owner"))
                REGISTRY.revoke_ref(record.ref)
                self.assertFalse(admitted.current())
                local_turn_admission.release_for_agent(self.agent, admitted)
        finally:
            REGISTRY.revoke_ref(record.ref)

    def test_group_or_non_viewer_row_never_gets_admission(self):
        self.row["request_id"] = "hosted:synthetic"
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            admitted = self.admit()
            self.assertEqual(admitted.reason, "local_submit_not_private")

    def test_visible_user_presentation_is_not_confused_with_hidden_or_automation(self):
        self.row["payload"]["display_v1"] = {"kind": "user"}
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            admitted = self.admit()
            self.assertTrue(admitted.current())
            local_turn_admission.release_for_agent(self.agent, admitted)

        self.row["request_id"] = "request-hidden"
        self.row["payload"]["display_v1"] = {"kind": "hidden"}
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            self.assertEqual(self.admit().reason, "local_submit_not_private")

    def test_claim_is_single_use_and_requires_exact_admission_id(self):
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        wrong = {**self.row, "admission_id": "other"}
        with local_turn_admission.claimed(self.authority, self.ref, wrong, self.live, None):
            self.assertEqual(self.admit().reason, "local_submit_not_private")
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            admitted = self.admit()
            self.assertTrue(admitted.current())
            local_turn_admission.release_for_agent(self.agent, admitted)
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            self.assertEqual(self.admit().reason, "local_submit_not_private")

    def test_socket_binding_change_and_shared_session_fail_closed(self):
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with patch("hermes_cli.web_session_sockets.admission_of", return_value="different-generation"):
            with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
                self.assertEqual(self.admit().reason, "local_submit_not_private")
        self.source.chat_type = "group"
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            self.assertEqual(self.admit().reason, "local_submit_not_private")

    def test_batch_claim_is_not_a_private_turn(self):
        local_turn_admission.stage(self.authority, self.ref, self.row["principal_id"],
                                   self.row["request_id"], self.row["admission_id"], self.transport)
        batched = {**self.row, "batch_ids": ("another-admission",)}
        with local_turn_admission.claimed(self.authority, self.ref, batched, self.live, None):
            self.assertEqual(self.admit().reason, "local_submit_not_private")

    def test_real_submit_registers_only_fresh_write_before_dispatch(self):
        from dataclasses import dataclass
        from unittest.mock import Mock
        import gateway.session_authority as authority_module

        @dataclass
        class Row:
            admission_id: str = "admission-1"

        actor = SimpleNamespace(subject="synthetic-owner", transport_id="socket-1")
        request = SimpleNamespace(ref=self.ref, request_id="request-1", intent="queue",
                                  payload={"text": "synthetic prompt"}, interrupt_admission_id=None)
        store = SimpleNamespace(admissions=SimpleNamespace(admit=Mock(side_effect=[(Row(), True), (Row(), False)])),
                                aio=SimpleNamespace(call=None))
        host = SimpleNamespace(profile_id=self.ref.profile_id, epoch=1, sessions={self.ref.session_id: self.live},
                               events={actor.transport_id: self.transport},
                               _require_admission_open=lambda **kw: None, gate_refusal=lambda **kw: None,
                               _schedule_admitted=lambda *args: None)
        order = []
        async def run_write(_host, write, **kwargs):
            result = write()
            order.append("dispatch")
            return result
        with patch.object(authority_module, "authority_persistence", return_value=store), \
                patch.object(authority_module, "tracked_write", side_effect=run_write), \
                patch.object(local_turn_admission, "stage", side_effect=lambda *args: order.append(("stage", args[4]))):
            for _ in range(2):
                self.loop.run_until_complete(authority_module.SessionAuthority._submit(
                    host, actor, request, _private_transport=self.transport))
        self.assertEqual(order, [("stage", "admission-1"), "dispatch", "dispatch"])

    def test_restart_without_ephemeral_transport_fails_closed(self):
        with local_turn_admission.claimed(self.authority, self.ref, self.row, self.live, None):
            admitted = self.admit()
            self.assertEqual(admitted.reason, "local_submit_not_private")


if __name__ == "__main__":
    unittest.main()
