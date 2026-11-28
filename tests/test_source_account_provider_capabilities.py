from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from palimpsest.knowledge_accounts import KnowledgeAccounts, SourceAccounts


class _Principal:
    agent = "capability-test"
    deployment = "test"
    workspace = "workspace"
    role = "admin"
    credential_id = "capability-test-credential"


class _Store:
    def __init__(self, root: Path):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self._path = str(root / "memory.db")

    @contextmanager
    def _connection(self, write=False):
        yield self.db


class ProviderAuthorizationCapabilityTests(unittest.TestCase):
    def _inventory(self, provider: str, *, connected: bool, available: bool):
        with tempfile.TemporaryDirectory(prefix="provider-capability-") as temporary:
            root = Path(temporary)
            account_rows = []
            if connected:
                account_rows.append(
                    {
                        "account_id": f"{provider}:account",
                        "provider": provider,
                        "owner_key": KnowledgeAccounts.owner_key(_Principal()),
                        "external_account_id": "synthetic-provider-account",
                        "credential_ref": "opaque:synthetic-account-ref",
                        "authorization_method": "operator-attached",
                        "state": "connected",
                    }
                )
            config = root / "accounts.json"
            config.write_text(json.dumps({"accounts": account_rows}), encoding="utf-8")
            config.chmod(0o600)
            store = _Store(root)
            try:
                with (
                    patch.dict(
                        os.environ,
                        {
                            "PALIMPSEST_GLAB_EXECUTABLE": "/configured/glab",
                            "PALIMPSEST_RCLONE_EXECUTABLE": "/configured/rclone",
                        },
                    ),
                    patch(
                        "shutil.which",
                        side_effect=lambda executable: (
                            "/configured/glab"
                            if executable == "/configured/glab"
                            and provider == "gitlab"
                            and available
                            else None
                        ),
                    ),
                ):
                    accounts = SourceAccounts(
                        store,
                        object(),
                        config,
                        credential_resolver=lambda _ref, _principal: "synthetic-token",
                        github_login=SimpleNamespace() if provider == "github" and available else None,
                    )
                if accounts.gitlab_login:
                    accounts.gitlab_login._device_supported = bool(
                        provider == "gitlab" and available
                    )
                accounts.google_login.status = lambda _principal: {
                    "configured": bool(provider == "google_drive" and available),
                    "authorization_method": "google-oauth2-pkce",
                }
                accounts.microsoft_login = SimpleNamespace(
                    status=lambda _principal: {
                        "configured": bool(provider == "onedrive" and available),
                        "authorization_method": "microsoft-device-code",
                        "tenant": "common",
                    }
                )
                with patch("shutil.which", return_value=None):
                    result = accounts.dispatch("source_accounts", {}, _Principal())
                return next(
                    row for row in result["providers"] if row["provider"] == provider
                )
            finally:
                store.db.close()

    def test_browser_authorization_is_available_with_or_without_existing_account(self):
        providers = ("google_drive", "onedrive", "github", "gitlab")
        for provider in providers:
            for connected in (False, True):
                with self.subTest(provider=provider, connected=connected):
                    row = self._inventory(provider, connected=connected, available=True)
                    self.assertEqual(row["state"], "connected" if connected else "setup_required")
                    self.assertTrue(row["capabilities"]["can_authorize"])
                    self.assertEqual(row["capabilities"]["can_attach"], connected)
                    self.assertEqual(
                        row["capabilities"]["can_configure"],
                        provider in {"google_drive", "onedrive"},
                    )
                    if provider == "onedrive" and not connected:
                        self.assertEqual(
                            row["authorization_method"], "microsoft-device-code"
                        )
                        self.assertEqual(row["configuration"]["tenant"], "common")

    def test_missing_provider_prerequisite_disables_authorization_in_both_states(self):
        providers = ("google_drive", "onedrive", "github", "gitlab")
        for provider in providers:
            for connected in (False, True):
                with self.subTest(provider=provider, connected=connected):
                    row = self._inventory(provider, connected=connected, available=False)
                    self.assertEqual(row["state"], "connected" if connected else "setup_required")
                    self.assertFalse(row["capabilities"]["can_authorize"])
                    self.assertEqual(row["capabilities"]["can_attach"], connected)


if __name__ == "__main__":
    unittest.main()
