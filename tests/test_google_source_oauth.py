import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from palimpsest.google_source_oauth import (
    DRIVE_SCOPE,
    GoogleSourceOAuth,
    validate_redirect_uri,
)
from palimpsest.identity import Identity
from palimpsest.knowledge_accounts import AccountError, FileCredentialVault


class GoogleSourceOAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.owner = Identity("alice", "test", "workspace")
        self.foreign = Identity("bob", "test", "workspace")
        self.now = 1000
        self.calls = []
        self.saved = []
        self.vault = FileCredentialVault(self.root / "vault" / "credentials.json")
        self.oauth = GoogleSourceOAuth(
            self.root,
            self.vault,
            self.connected,
            transport=self.transport,
            clock=lambda: self.now,
        )
        self.callback = (
            "https://palimpsest.example.test:17840/auth/source/google/callback"
        )
        self.oauth.configure(
            self.owner,
            "123-test.apps.googleusercontent.com",
            "CLIENT-SECRET-SENTINEL",
            self.callback,
        )

    def connected(self, principal, ref, metadata):
        self.saved.append((principal, ref, metadata))
        return "google_drive:account"

    def transport(self, method, url, headers, body, max_bytes):
        self.calls.append((method, url, parse_qs(body.decode())))
        return (
            200,
            {},
            json.dumps(
                {
                    "access_token": "ACCESS-TOKEN-SENTINEL",
                    "refresh_token": "REFRESH-TOKEN-SENTINEL",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": DRIVE_SCOPE,
                }
            ).encode(),
        )

    def flow(self):
        begin = self.oauth.begin(self.owner)
        return begin, parse_qs(urlsplit(begin["authorization_uri"]).query)

    def test_real_pkce_offline_flow_scopes_owner_and_secret_storage(self):
        begin, query = self.flow()
        self.assertEqual(query["scope"], [DRIVE_SCOPE])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["redirect_uri"], [self.callback])
        self.assertNotIn("CLIENT-SECRET-SENTINEL", json.dumps(begin))
        result = self.oauth.complete(
            self.owner,
            begin["authorization_id"],
            "GOOGLE-CODE-SENTINEL",
            query["state"][0],
        )
        self.assertEqual(result["state"], "connected")
        verifier = self.calls[0][2]["code_verifier"][0]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.assertEqual(challenge, query["code_challenge"][0])
        principal, ref, _ = self.saved[0]
        self.assertIsNone(self.vault.resolve(ref, self.foreign))
        self.assertEqual(
            self.oauth.resolve_access_token(ref, principal), "ACCESS-TOKEN-SENTINEL"
        )
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.vault.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.oauth.apps.path.stat().st_mode & 0o777, 0o600)
        for value in (begin, result, self.oauth.status(self.owner)):
            self.assertNotIn("CLIENT-SECRET-SENTINEL", json.dumps(value))
            self.assertNotIn("ACCESS-TOKEN-SENTINEL", json.dumps(value))
            self.assertNotIn("REFRESH-TOKEN-SENTINEL", json.dumps(value))

    def test_reported_authorization_window_counts_down_from_owner_bound_monotonic_deadline(self):
        from unittest.mock import patch

        with patch("palimpsest.google_source_oauth.time.monotonic", return_value=12.0):
            begin = self.oauth.begin(self.owner)
        self.assertEqual(begin["authorization_expires_in_ms"], 600_000)
        with patch("palimpsest.google_source_oauth.time.monotonic", return_value=12.375):
            pending = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(pending["authorization_expires_in_ms"], 599_625)
        self.now += 599
        with patch("palimpsest.google_source_oauth.time.monotonic", return_value=12.375):
            wall_bound = self.oauth.poll(self.owner, begin["authorization_id"])
        self.assertEqual(wall_bound["authorization_expires_in_ms"], 1_000)
        with self.assertRaises(AccountError):
            self.oauth.poll(self.foreign, begin["authorization_id"])

    def test_cross_owner_forged_state_expiry_and_callback_replay_fail_before_exchange(
        self,
    ):
        begin, query = self.flow()
        ident, state = begin["authorization_id"], query["state"][0]
        with self.assertRaises(AccountError):
            self.oauth.complete(self.foreign, ident, "code", state)
        with self.assertRaises(AccountError):
            self.oauth.complete(self.owner, ident, "code", "forged")
        self.assertEqual(self.calls, [])
        self.oauth.complete(self.owner, ident, "code", state)
        with self.assertRaises(AccountError):
            self.oauth.complete(self.owner, ident, "code", state)
        self.assertEqual(len(self.calls), 1)
        begin, query = self.flow()
        self.now += 601
        self.assertEqual(
            self.oauth.poll(self.owner, begin["authorization_id"])["state"], "expired"
        )
        with self.assertRaises(AccountError):
            self.oauth.complete(
                self.owner, begin["authorization_id"], "code", query["state"][0]
            )
        self.assertEqual(len(self.calls), 1)

    def test_token_refresh_updates_vault_without_reauthorizing_or_returning_secret(
        self,
    ):
        begin, query = self.flow()
        self.oauth.complete(
            self.owner, begin["authorization_id"], "code", query["state"][0]
        )
        ref = self.saved[0][1]
        self.now += 3601
        self.assertEqual(
            self.oauth.resolve_access_token(ref, self.owner), "ACCESS-TOKEN-SENTINEL"
        )
        self.assertEqual(self.calls[-1][2]["grant_type"], ["refresh_token"])
        self.assertEqual(len(self.saved), 1)
        self.assertGreater(
            json.loads(self.vault.resolve(ref, self.owner))["expires_at"], self.now
        )

    def test_provider_failure_details_never_escape(self):
        self.oauth.transport = lambda *args: (
            400,
            {},
            b'{"error":"CLIENT-SECRET-SENTINEL"}',
        )
        begin, query = self.flow()
        with self.assertRaises(AccountError) as error:
            self.oauth.complete(
                self.owner, begin["authorization_id"], "code", query["state"][0]
            )
        self.assertNotIn("CLIENT-SECRET-SENTINEL", str(error.exception))
        self.assertEqual(self.saved, [])
        self.assertEqual(
            self.oauth.poll(self.owner, begin["authorization_id"])["state"], "failed"
        )

    def test_config_change_withdraws_old_flow_and_configuration_is_owner_scoped(self):
        begin, query = self.flow()
        self.assertFalse(self.oauth.status(self.foreign)["configured"])
        self.oauth.configure(
            self.owner,
            "456-new.apps.googleusercontent.com",
            "different-secret",
            self.callback,
        )
        with self.assertRaises(AccountError):
            self.oauth.complete(
                self.owner, begin["authorization_id"], "code", query["state"][0]
            )
        self.assertEqual(self.calls, [])

    def test_ip_insecure_or_noncallback_redirect_refused(self):
        for uri in (
            "https://192.0.2.63:17840/auth/source/google/callback",
            "http://palimpsest.example.test/auth/source/google/callback",
            "https://palimpsest.example.test/other",
            self.callback + "?code=anything",
        ):
            with self.subTest(uri=uri), self.assertRaises(AccountError):
                validate_redirect_uri(uri)
        self.assertEqual(validate_redirect_uri(self.callback), self.callback)
