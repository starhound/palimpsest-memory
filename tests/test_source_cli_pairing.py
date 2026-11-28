"""Owner-bound, one-use CLI pairing on the real HTTPS dashboard boundary."""

import hashlib
import json
import unittest
from unittest.mock import Mock, patch

from adapters.local_ui_source_cli import (
    DOWNLOAD_PATH,
    PATH,
    SCOPES,
    PairingRefused,
    Pairings,
)
from tests import test_source_auth_transport as transport_fixture


class PairingRegistryTests(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.registry = Pairings(clock=lambda: self.now[0], capacity=2)

    def begin(self, owner="owner", **overrides):
        args = {
            "session_key": owner,
            "origin": "https://dashboard.example.test",
            "authorization_id": "auth:" + "a" * 32,
            "provider": "google_drive",
            "scopes": list(SCOPES["google_drive"]),
        }
        args.update(overrides)
        return self.registry.begin(**args)

    def lookup(self, result, **kwargs):
        return self.registry.lookup(
            result["pairing_id"], result["pairing_code"], **kwargs
        )

    def test_only_hash_is_retained_and_command_excludes_code(self):
        result = self.begin()
        stored = self.lookup(result)
        self.assertNotIn(result["pairing_code"], repr(self.registry.flows))
        self.assertNotIn(result["pairing_code"], result["helper_command"])
        self.assertEqual(stored["session_key"], "owner")
        self.assertEqual(stored["scopes"], list(SCOPES["google_drive"]))

    def test_wrong_code_expiry_and_one_use(self):
        result = self.begin()
        with self.assertRaises(PairingRefused):
            self.registry.lookup(result["pairing_id"], "b" * 43)
        self.lookup(result, claim=True)
        with self.assertRaises(PairingRefused):
            self.lookup(result, claim=True)
        fresh = self.begin()
        self.now[0] += 600
        with self.assertRaises(PairingRefused):
            self.lookup(fresh)

    def test_fresh_user_action_supersedes_prior_code_and_bounds_capacity(self):
        first = self.begin()
        self.begin()
        with self.assertRaises(PairingRefused):
            self.lookup(first)
        self.begin(owner="second")
        with self.assertRaises(PairingRefused):
            self.begin(owner="third")
        self.now[0] += 601
        self.begin(owner="third")
        self.assertEqual(len(self.registry.flows), 1)

    def test_invalid_scope_provider_and_origins_are_never_ready(self):
        for overrides in (
            {"scopes": ["https://www.googleapis.com/auth/drive"]},
            {"scopes": ["Files.ReadWrite.All"]},
            {"provider": "github"},
            {"origin": "http://dashboard.example.test"},
            {"origin": "https://name:password@dashboard.example.test"},
            {"origin": "https://dashboard.example.test/other"},
            {"origin": "https://dashboard.example.test?code=unsafe"},
            {"authorization_id": "foreign:123"},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(PairingRefused):
                self.begin(**overrides)


class PairingHTTPSBoundaryTests(unittest.TestCase):
    def setUp(self):
        # Compose the existing real TLS fixture without rediscovering its tests.
        self.fixture = transport_fixture.SourceAuthTransportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.viewer = self.fixture.viewer
        self.backend = self.viewer.admin_backend
        self.backend.workspace = Mock(
            return_value={
                "provider": "google_drive",
                "state": "client_authorize_required",
                "authorization_id": "auth:" + "a" * 32,
                "authorization_method": "rclone-browser-helper",
                "scopes": list(SCOPES["google_drive"]),
            }
        )
        self.backend.source_secret = Mock(
            return_value={
                "state": "connected",
                "account_id": "google_drive:fixture",
                "credential_json": "SHOULD-NOT-BE-RETURNED",
            }
        )

    def begin(self):
        self.fixture.login()
        status, raw, _ = self.fixture.request(
            "/api/knowledge",
            {"operation": "source_authorize", "args": {"provider": "google_drive"}},
        )
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)
        return {
            "pairing_id": result["pairing_id"],
            "code": result["pairing_code"],
        }

    def call(self, pairing, action="describe", **extra):
        return self.fixture.request(
            PATH, dict(pairing, action=action, **extra), cookies={}
        )

    def test_cookie_free_pairing_completes_only_named_secret_route_once(self):
        pairing = self.begin()
        status, raw, _ = self.call(pairing)
        self.assertEqual(status, 200, raw)
        descriptor = json.loads(raw)
        self.assertEqual(descriptor["scopes"], list(SCOPES["google_drive"]))
        self.assertEqual(set(descriptor), {"provider", "scopes", "expires_in"})
        self.assertLessEqual(descriptor["expires_in"], 600)
        credential = '{"access_token":"PRIVATE-TOKEN"}'
        with patch.object(
            self.fixture.service,
            "dispatch",
            side_effect=AssertionError("credentials must not use generic dispatch"),
        ):
            status, raw, _ = self.call(pairing, "complete", credential_json=credential)
        self.assertEqual(status, 200, raw)
        self.assertEqual(
            json.loads(raw),
            {"state": "connected", "account_id": "google_drive:fixture"},
        )
        self.backend.source_secret.assert_called_once_with(
            "/v1/source-authorization-complete",
            {"authorization_id": "auth:" + "a" * 32, "credential_json": credential},
        )
        self.assertEqual(
            self.call(pairing, "complete", credential_json=credential)[0], 400
        )
        self.assertEqual(self.fixture.request("/api/settings", {}, cookies={})[0], 401)
        self.fixture.trace.assert_not_called()
        self.fixture.engine.graph_activity.publish_request.assert_not_called()

    def test_nonmanager_cannot_create_pairing_and_foreign_code_cannot_redeem(self):
        self.fixture.request("/api/login", {"code": self.viewer.code})
        status, _, _ = self.fixture.request(
            "/api/knowledge",
            {"operation": "source_authorize", "args": {"provider": "google_drive"}},
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.viewer.source_cli_pairings.flows, {})
        pairing = self.begin()
        pairing["code"] = "b" * 43
        self.assertEqual(
            self.call(pairing, "complete", credential_json="TOKEN")[0], 400
        )
        self.backend.source_secret.assert_not_called()

    def test_expired_management_session_and_foreign_origin_refuse_before_exchange(self):
        pairing = self.begin()
        bad_origin = self.fixture.request(
            PATH,
            dict(pairing, action="complete", credential_json="TOKEN"),
            cookies={},
            origin="https://attacker.example",
        )
        self.assertEqual(bad_origin[0], 403)
        sid = self.fixture.cookies["pm_session"]
        key = hashlib.sha256(sid.encode()).hexdigest()
        with self.viewer.lock:
            self.viewer.admin_sessions[key] = 0
        self.assertEqual(
            self.call(pairing, "complete", credential_json="TOKEN")[0], 400
        )
        self.backend.source_secret.assert_not_called()

    def test_invalid_payloads_do_not_consume_a_valid_pairing(self):
        pairing = self.begin()
        self.assertEqual(
            self.call(pairing, "complete", credential_json="x" * 8193)[0], 400
        )
        self.assertEqual(self.call(pairing, "browse")[0], 400)
        self.assertEqual(self.call(pairing, "describe", workspace="foreign")[0], 400)
        self.assertEqual(self.call(pairing)[0], 200)
        self.backend.source_secret.assert_not_called()

    def test_standalone_helper_download_requires_management_and_contains_no_pairing(
        self,
    ):
        self.assertEqual(self.fixture.request(DOWNLOAD_PATH, method="GET")[0], 403)
        pairing = self.begin()
        status, raw, headers = self.fixture.request(DOWNLOAD_PATH, method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/x-python; charset=utf-8")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(pairing["code"].encode(), raw)
        self.assertNotIn(pairing["pairing_id"].encode(), raw)
        self.assertIn(b"def main", raw)
        self.assertIn(b"if __name__", raw)
        compile(raw, "downloaded-helper.py", "exec")
