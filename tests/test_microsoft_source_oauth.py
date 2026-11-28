import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs

from palimpsest.identity import Identity
from palimpsest.knowledge_accounts import AccountError, FileCredentialVault
from palimpsest.microsoft_oauth_http import SCOPES
from palimpsest.microsoft_source_oauth import MicrosoftSourceOAuth


class MicrosoftSourceOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.owner = Identity("alice", "test", "workspace")
        self.other = Identity("bob", "test", "workspace")
        self.now = 1000
        self.oauth_calls = []
        self.graph_calls = []
        self.saved = []
        self.responses = []
        self.vault = FileCredentialVault(self.root / "vault" / "credentials.json")
        self.oauth = MicrosoftSourceOAuth(
            self.root, self.vault, self.connected,
            transport=self.transport, graph_transport=self.graph,
            clock=lambda: self.now,
        )

    def connected(self, principal, ref, metadata):
        self.saved.append((principal, ref, metadata))
        return "onedrive:account"

    def transport(self, method, url, headers, body, max_bytes):
        self.oauth_calls.append((method, url, parse_qs(body.decode())))
        if self.responses:
            return self.responses.pop(0)
        if url.endswith("/devicecode"):
            payload = {
                "device_code": "DEVICE-CODE-PRIVATE",
                "user_code": "ABCD-EFGH",
                "verification_uri": "https://microsoft.com/devicelogin",
                "expires_in": 900,
                "interval": 5,
            }
        else:
            payload = {
                "access_token": "ACCESS-TOKEN-PRIVATE",
                "refresh_token": "REFRESH-TOKEN-PRIVATE",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": SCOPES,
            }
        return 200, {}, json.dumps(payload).encode()

    def graph(self, method, url, headers, body, max_bytes):
        self.graph_calls.append((method, url, headers))
        return 200, {}, b'{"id":"drive-id-123","driveType":"personal"}'

    def configured(self):
        return self.oauth.configure(self.owner, "12345678-abcd-4321-abcd-123456789012", "consumers")

    def test_begin_is_explicit_public_client_flow_and_hides_device_secret(self):
        self.configured()
        self.assertEqual(self.oauth_calls, [])
        begin = self.oauth.begin(self.owner)
        self.assertEqual(len(self.oauth_calls), 1)
        method, url, fields = self.oauth_calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode")
        self.assertEqual(fields, {"client_id": ["12345678-abcd-4321-abcd-123456789012"], "scope": [SCOPES]})
        self.assertEqual(begin["scopes"], ["Files.Read", "offline_access"])
        self.assertTrue(begin["authorization_id"].startswith("microsoft:"))
        serialized = json.dumps(begin)
        self.assertNotIn("DEVICE-CODE-PRIVATE", serialized)
        self.assertNotIn("ACCESS-TOKEN-PRIVATE", serialized)
        self.assertNotIn("REFRESH-TOKEN-PRIVATE", serialized)
        self.assertEqual(self.oauth.status(self.other)["configured"], False)

    def test_pending_window_is_monotonic_and_slow_down_state_is_explicit(self):
        from unittest.mock import patch

        self.configured()
        with patch("palimpsest.microsoft_source_oauth.time.monotonic", return_value=25.0):
            begin = self.oauth.begin(self.owner)
        self.assertEqual(begin["authorization_expires_in_ms"], 900_000)
        with patch("palimpsest.microsoft_source_oauth.time.monotonic", return_value=25.25):
            pending = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(pending["authorization_expires_in_ms"], 899_750)
        self.now += 1
        with patch("palimpsest.microsoft_source_oauth.time.monotonic", return_value=25.25):
            wall_bound = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(wall_bound["authorization_expires_in_ms"], 899_000)
        self.now += 5
        self.responses.append((400, {}, b'{"error":"slow_down"}'))
        with patch("palimpsest.microsoft_source_oauth.time.monotonic", return_value=25.5):
            slowed = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertTrue(slowed["provider_slowdown"])
        self.assertEqual(slowed["interval"], 10)

    def test_poll_interval_pending_slow_down_then_success_stores_owner_bound_bundle(self):
        self.configured()
        begin = self.oauth.begin(self.owner)
        ident = begin["authorization_id"]
        self.now += 5
        self.responses.append((400, {}, b'{"error":"authorization_pending"}'))
        self.assertEqual(self.oauth.poll(self.owner, ident)["state"], "pending")
        calls = len(self.oauth_calls)
        self.now += 4
        self.assertEqual(self.oauth.poll(self.owner, ident)["state"], "pending")
        self.assertEqual(len(self.oauth_calls), calls)
        self.now += 1
        self.responses.append((400, {}, b'{"error":"slow_down"}'))
        slowed = self.oauth.poll(self.owner, ident)
        self.assertEqual(slowed["state"], "pending")
        self.assertEqual(slowed["interval"], 10)
        self.assertEqual(self.oauth.flows[ident]["interval"], 10)
        calls = len(self.oauth_calls)
        self.now += 9
        self.oauth.poll(self.owner, ident)
        self.assertEqual(len(self.oauth_calls), calls)
        self.now += 1
        result = self.oauth.poll(self.owner, ident)
        self.assertEqual(result, {"authorization_id": ident, "provider": "onedrive", "state": "connected", "account_id": "onedrive:account"})
        self.assertEqual(self.graph_calls[0][1], "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType")
        principal, ref, metadata = self.saved[0]
        self.assertEqual(principal, self.owner)
        self.assertEqual(metadata["drive_id"], "drive-id-123")
        self.assertEqual(metadata["drive_type"], "personal")
        self.assertEqual(metadata["external_account_id"], "drive-id-123")
        self.assertEqual(metadata["method"], "microsoft-device-code")
        self.assertIsNone(self.vault.resolve(ref, self.other))
        self.assertEqual(self.oauth.resolve_access_token(ref, self.owner), "ACCESS-TOKEN-PRIVATE")
        self.assertEqual(self.vault.path.stat().st_mode & 0o777, 0o600)
        for value in (begin, result, self.oauth.status(self.owner)):
            text = json.dumps(value)
            self.assertNotIn("DEVICE-CODE-PRIVATE", text)
            self.assertNotIn("ACCESS-TOKEN-PRIVATE", text)
            self.assertNotIn("REFRESH-TOKEN-PRIVATE", text)

    def test_owner_denial_expiry_and_config_change_refuse_poll(self):
        self.configured()
        begin = self.oauth.begin(self.owner)
        with self.assertRaises(AccountError):
            self.oauth.poll(self.other, begin["authorization_id"])
        self.now += 901
        self.assertEqual(self.oauth.poll(self.owner, begin["authorization_id"])["state"], "expired")
        self.assertEqual(len(self.oauth_calls), 1)
        begin = self.oauth.begin(self.owner)
        self.oauth.configure(self.owner, "abcdefab-1234-1234-1234-abcdefabcdef", "common")
        self.now += 5
        with self.assertRaises(AccountError):
            self.oauth.poll(self.owner, begin["authorization_id"])

    def test_decline_and_expired_provider_errors_are_terminal_without_secret_output(self):
        self.configured()
        begin = self.oauth.begin(self.owner)
        self.now += 5
        self.responses.append((400, {}, b'{"error":"authorization_declined","error_description":"secret"}'))
        result = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(result["state"], "denied")
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.oauth.poll(self.owner, begin["authorization_id"])["state"], "denied")

    def test_refresh_is_owner_bound_and_updates_only_the_vault(self):
        self.configured()
        begin = self.oauth.begin(self.owner)
        self.now += 5
        self.responses.append((200, {}, json.dumps({
            "access_token": "FIRST-ACCESS",
            "refresh_token": "FIRST-REFRESH",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "Files.Read",
        }).encode()))
        self.oauth.poll(self.owner, begin["authorization_id"])
        ref = self.saved[0][1]
        self.now += 3601
        self.assertEqual(self.oauth.resolve_access_token(ref, self.owner), "ACCESS-TOKEN-PRIVATE")
        method, url, fields = self.oauth_calls[-1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/oauth2/v2.0/token"))
        self.assertEqual(fields["grant_type"], ["refresh_token"])
        self.assertEqual(fields["scope"], [SCOPES])
        self.assertIsNone(self.oauth.resolve_access_token(ref, self.other))

    def test_invalid_public_client_id_and_tenant_are_refused(self):
        for client_id, tenant in (("not-a-guid", "common"), ("12345678-abcd-4321-abcd-123456789012", "../common")):
            with self.subTest(client_id=client_id, tenant=tenant), self.assertRaises(AccountError):
                self.oauth.configure(self.owner, client_id, tenant)
        self.assertFalse(self.oauth.status(self.owner)["configured"])

    def test_graph_or_callback_failure_never_leaves_credential(self):
        self.configured()
        self.graph = lambda *args: (403, {}, b"forbidden")
        self.oauth.graph_transport = self.graph
        begin = self.oauth.begin(self.owner)
        self.now += 5
        with self.assertRaises(AccountError):
            self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(self.saved, [])
        self.assertEqual(self.vault._load(), {})

        self.graph = lambda *args: (200, {}, b'{"id":"drive-id-123","driveType":"business"}')
        self.oauth.graph_transport = self.graph
        self.oauth.on_connected = lambda *args: (_ for _ in ()).throw(RuntimeError("callback"))
        begin = self.oauth.begin(self.owner)
        self.now += 5
        with self.assertRaises(AccountError):
            self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(self.vault._load(), {})

    def test_expiry_during_graph_lookup_refuses_late_token_persistence(self):
        self.configured()
        begin = self.oauth.begin(self.owner)
        self.now += 5

        def slow_graph(*args):
            self.now += 901
            return 200, {}, b'{"id":"drive-id-123","driveType":"business"}'

        self.oauth.graph_transport = slow_graph
        with self.assertRaises(AccountError):
            self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(self.saved, [])
        self.assertEqual(self.vault._load(), {})
        self.assertEqual(self.oauth.poll(self.owner, begin["authorization_id"])["state"], "expired")


if __name__ == "__main__":
    unittest.main()
