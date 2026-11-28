import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from palimpsest.knowledge_accounts import AccountError, SourceAccounts


def fake_rclone_bin(root):
    """Create a test-owned rclone executable for CLI-dependent fixtures."""
    executable_dir = root / "fake-bin"
    executable_dir.mkdir()
    executable = executable_dir / "rclone"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o700)
    return executable_dir


class MemoryStore:
    def __init__(self, owner):
        self.db = sqlite3.connect(":memory:")
        owner.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self._path = tempfile.gettempdir() + "/palimpsest-test.db"
        self.namespace = "test"
        self.workspace = "team"

    @contextmanager
    def _connection(self, write=False):
        try:
            yield self.db
            if write:
                self.db.commit()
        except Exception:
            if write:
                self.db.rollback()
            raise

    @contextmanager
    def transaction(self):
        try:
            yield self.db
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise


class KnowledgeStub:
    def __init__(self, store):
        self.store = store
        self.registered = []
        self.synced = []
        self.generation = 0

    def register_attached_source(self, *, receipt, label, acl, principal):
        self.registered.append((receipt, label, acl))
        return {"source_id": "source-1", "state": "active", "generation": 0}

    def dispatch(self, op, args, principal):
        if op == "source_inspect":
            return {"state": {"generation": self.generation}}
        raise AssertionError(op)

    def source_sync(self, args, principal, finalizer):
        pass

    def sync_with_finalizer(self, args, principal, finalizer):
        self.synced.append(args)
        self.generation += 1
        finalizer(
            self.store.db,
            {"generation": self.generation - 1, "state": "active"},
            {"generation": self.generation, "new_chunks": 1},
        )
        return {
            "source_id": args["source_id"],
            "generation": self.generation,
            "new_chunks": 1,
            "reused_chunks": 0,
            "withdrawn_documents": 0,
        }


class Principal:
    agent = "alice"
    deployment = "test"
    workspace = "team"
    role = "admin"
    credential_id = "credential-test"


class SourceAccountsTests(unittest.TestCase):
    def test_google_reconnect_identity_is_provider_keyed_and_does_not_rebind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            store = MemoryStore(self)
            accounts = SourceAccounts(store, KnowledgeStub(store), config)
            principal = Principal()
            owner = accounts._owner(principal)

            first_id = accounts._store_google_account(
                principal,
                "google-credential-first",
                {
                    "method": "google-oauth2-pkce",
                    "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
                    "provider_identity": {
                        "provider_id": "drive-user-1001",
                        "display": "maya.chen@example.org",
                    },
                },
            )
            accounts._ensure_schema()
            store.db.execute(
                "INSERT INTO source_account_bindings(binding_id,source_id,owner_key,account_id,selection_id,provider,selection_json,generation,state,share_with_workspace,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "binding-1", "source-1", owner, first_id, "file-1",
                    "google_drive", '{"label":"Engineering handbook"}', 1,
                    "active", 0, "2026-11-13T00:00:00Z", "2026-11-13T00:00:00Z",
                ),
            )
            second_id = accounts._store_google_account(
                principal,
                "google-credential-second",
                {
                    "method": "google-oauth2-pkce",
                    "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
                    "provider_identity": {
                        "provider_id": "drive-user-2002",
                        "display": "maya.chen@example.org",
                    },
                },
            )
            same_identity_id = accounts._store_google_account(
                principal,
                "google-credential-refreshed",
                {
                    "method": "google-oauth2-pkce",
                    "scopes": ["https://www.googleapis.com/auth/drive.readonly"],
                    "provider_identity": {
                        "provider_id": "drive-user-1001",
                        "display": "maya.changed@example.org",
                    },
                },
            )
            unverified_id = accounts._store_google_account(
                principal,
                "google-credential-unverified",
                {"method": "google-oauth2-pkce", "scopes": []},
            )

            self.assertNotEqual(first_id, second_id)
            self.assertEqual(first_id, same_identity_id)
            self.assertEqual(
                store.db.execute(
                    "SELECT label FROM source_account_profiles WHERE account_id=?",
                    (first_id,),
                ).fetchone()[0],
                "maya.changed@example.org",
                "a changed display identity keeps the same provider account ID",
            )
            self.assertNotEqual(first_id, unverified_id)
            self.assertTrue(unverified_id.startswith("google_drive:unverified:"))
            binding = store.db.execute(
                "SELECT account_id FROM source_account_bindings WHERE source_id='source-1'"
            ).fetchone()
            self.assertEqual(binding["account_id"], first_id)
            profiles = {
                row["account_id"]: dict(row)
                for row in store.db.execute(
                    "SELECT account_id,external_account_id,label,credential_ref FROM source_account_profiles WHERE owner_key=?",
                    (owner,),
                )
            }
            self.assertEqual(profiles[first_id]["credential_ref"], "google-credential-refreshed")
            self.assertEqual(profiles[first_id]["label"], "maya.changed@example.org")
            self.assertEqual(profiles[second_id]["label"], "maya.chen@example.org")
            self.assertEqual(profiles[unverified_id]["label"], "Google Drive")

    def test_google_identity_lookup_uses_existing_drive_scope_and_untrusted_fields_fail_closed(self):
        from unittest.mock import patch

        from palimpsest.knowledge_connectors import GoogleDriveClient

        with patch.object(
            GoogleDriveClient,
            "_json",
            return_value=(
                {"user": {"permissionId": "drive-user-1001", "emailAddress": "maya.chen@example.org"}},
                {},
            ),
        ) as request:
            identity = SourceAccounts._lookup_google_identity(
                Principal(), "provider-access-token"
            )
        self.assertEqual(
            identity,
            {"provider_id": "drive-user-1001", "display": "maya.chen@example.org"},
        )
        self.assertEqual(request.call_args.args[0], "https://www.googleapis.com/drive/v3/about?fields=user(permissionId,emailAddress)")
        self.assertEqual(request.call_args.kwargs["max_bytes"], 16_384)
        with patch.object(
            GoogleDriveClient,
            "_json",
            return_value=({"user": {"permissionId": "drive-user-1001"}}, {}),
        ):
            self.assertIsNone(
                SourceAccounts._lookup_google_identity(
                    Principal(), "provider-access-token"
                )
            )

    def test_access_token_expiry_is_reported_only_from_explicit_owner_bound_metadata(self):
        import datetime
        from unittest.mock import Mock

        from palimpsest.knowledge_accounts import ProviderProfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MemoryStore(self)
            accounts = SourceAccounts(store, KnowledgeStub(store), root / "accounts.json")
            accounts.data_root = root
            accounts.vault = __import__(
                "palimpsest.knowledge_accounts", fromlist=["FileCredentialVault"]
            ).FileCredentialVault(root / "vault.json")
            expiry = 1_814_000_000
            ref = accounts.vault.store(
                Principal(),
                json.dumps({"kind": "google-oauth2-token", "access_token": "private", "expires_at": expiry}),
                {"provider": "google_drive"},
            )
            profile = ProviderProfile(
                "google_drive:account",
                "google_drive",
                accounts._owner(Principal()),
                "drive",
                credential_ref=ref,
                authorization_method="google-oauth2-pkce",
            )
            accounts.vault.resolve = Mock(wraps=accounts.vault.resolve)
            actual = accounts._reported_access_token_expiry(profile, Principal())
            expected = datetime.datetime.fromtimestamp(
                expiry, tz=datetime.timezone.utc
            ).isoformat(timespec="seconds").replace("+00:00", "Z")
            self.assertEqual(actual, expected)
            self.assertEqual(accounts.vault.resolve.call_args.args[0], ref)
            self.assertEqual(
                accounts._owner(accounts.vault.resolve.call_args.args[1]),
                accounts._owner(Principal()),
            )

            missing_ref = accounts.vault.store(
                Principal(),
                json.dumps({"kind": "google-oauth2-token", "access_token": "private"}),
                {"provider": "google_drive"},
            )
            missing_profile = ProviderProfile(
                "google_drive:account",
                "google_drive",
                accounts._owner(Principal()),
                "drive",
                credential_ref=missing_ref,
                authorization_method="google-oauth2-pkce",
            )
            self.assertIsNone(
                accounts._reported_access_token_expiry(missing_profile, Principal())
            )

            other_owner = SimpleNamespace(
                agent="bob", deployment="test", workspace="team", role="admin"
            )
            self.assertIsNone(
                accounts._reported_access_token_expiry(profile, other_owner)
            )

    def test_rclone_access_token_expiry_read_is_private_bounded_and_owner_bound(self):
        import datetime

        from palimpsest.knowledge_accounts import ProviderProfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MemoryStore(self)
            accounts = SourceAccounts(store, KnowledgeStub(store), root / "accounts.json")
            owner = accounts._owner(Principal())
            config = root / "rclone.conf"
            config.write_text(
                '[drive]\ntype = drive\ntoken = {"expiry":"2026-11-22T12:00:00Z"}\n',
                encoding="utf-8",
            )
            config.chmod(0o600)
            profile = ProviderProfile(
                "google_drive:cli",
                "google_drive",
                owner,
                "drive",
                config_path=str(config),
                remote="drive",
                authorization_method="google-drive-cli-oauth",
            )
            self.assertEqual(
                accounts._reported_access_token_expiry(profile, Principal()),
                datetime.datetime.fromisoformat("2026-11-22T12:00:00+00:00")
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
            )
            wrong_owner = ProviderProfile(
                profile.profile_id,
                profile.provider,
                "other-owner",
                profile.external_account_id,
                config_path=profile.config_path,
                remote=profile.remote,
                authorization_method=profile.authorization_method,
            )
            self.assertIsNone(
                accounts._reported_access_token_expiry(wrong_owner, Principal())
            )

            malformed = root / "malformed.conf"
            malformed.write_text("[drive\n", encoding="utf-8")
            malformed.chmod(0o600)
            self.assertIsNone(
                accounts._reported_access_token_expiry(
                    ProviderProfile(
                        profile.profile_id,
                        profile.provider,
                        owner,
                        profile.external_account_id,
                        config_path=str(malformed),
                        remote="drive",
                        authorization_method=profile.authorization_method,
                    ),
                    Principal(),
                )
            )

            oversized = root / "oversized.conf"
            oversized.write_bytes(b"x" * 1_048_577)
            oversized.chmod(0o600)
            self.assertIsNone(
                accounts._reported_access_token_expiry(
                    ProviderProfile(
                        profile.profile_id,
                        profile.provider,
                        owner,
                        profile.external_account_id,
                        config_path=str(oversized),
                        remote="drive",
                        authorization_method=profile.authorization_method,
                    ),
                    Principal(),
                )
            )

            symlink = root / "linked.conf"
            symlink.symlink_to(config)
            self.assertIsNone(
                accounts._reported_access_token_expiry(
                    ProviderProfile(
                        profile.profile_id,
                        profile.provider,
                        owner,
                        profile.external_account_id,
                        config_path=str(symlink),
                        remote="drive",
                        authorization_method=profile.authorization_method,
                    ),
                    Principal(),
                )
            )

    def test_token_metadata_growth_is_bounded_in_bytes_before_decoding(self):
        from unittest.mock import patch

        from palimpsest.knowledge_accounts import ProviderProfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            accounts = SourceAccounts(MemoryStore(self), KnowledgeStub(None), root / "accounts.json")
            config = root / "rclone.conf"
            config.write_text('[drive]\ntoken = {"expiry":"2026-11-22T12:00:00Z"}\n', encoding="utf-8")
            config.chmod(0o600)
            initial_stat = config.stat()
            config.write_text(config.read_text() + "padding = " + "é" * 550_000, encoding="utf-8")
            profile = ProviderProfile(
                "google_drive:cli", "google_drive", accounts._owner(Principal()), "drive",
                config_path=str(config), remote="drive", authorization_method="google-drive-cli-oauth",
            )
            # Model an append between fstat and read. The raw stream must still
            # enforce its byte bound, independent of Unicode character count.
            with patch("palimpsest.knowledge_accounts.os.fstat", return_value=initial_stat):
                self.assertIsNone(accounts._reported_access_token_expiry(profile, Principal()))

    def test_failed_document_parse_is_bound_to_attempt_without_advancing_source(self):
        import subprocess
        from unittest.mock import patch

        from palimpsest.knowledge_sources import KnowledgeInputFailure, KnowledgeSources
        from palimpsest.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            config = root / "accounts.json"
            config.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "local-account",
                                "provider": "local_git",
                                "owner_key": "team\x1falice\x1ftest",
                                "external_account_id": "repo",
                                "repository_alias": "repo",
                                "selections": [
                                    {
                                        "selection_id": "main",
                                        "kind": "repository",
                                        "label": "Main",
                                        "ref": "HEAD",
                                    }
                                ],
                            }
                        ],
                        "repositories": {"repo": str(repo)},
                    }
                )
            )
            config.chmod(0o600)
            store = Store(root / "memory.db", namespace="test", workspace="team")
            knowledge = KnowledgeSources(store)
            knowledge.initialize()
            accounts = SourceAccounts(store, knowledge, config)
            attached = accounts.dispatch(
                "source_attach",
                {"account_id": "local-account", "selection_id": "main"},
                Principal(),
            )
            initial = {
                "records": [
                    {
                        "external_id": "doc-a",
                        "path": "docs/a.md",
                        "revision": "r1",
                        "content": "first indexed document",
                        "mime_type": "text/markdown",
                    },
                    {
                        "external_id": "doc-b",
                        "path": "docs/b.md",
                        "revision": "r1",
                        "content": "second indexed document",
                        "mime_type": "text/markdown",
                    },
                ],
                "revision": "r1",
                "delta_token": "cursor-r1",
                "complete": True,
            }
            attempted = {
                "records": [
                    {
                        "external_id": "doc-a",
                        "path": "docs/a.md",
                        "revision": "r2",
                        "content": "updated first document",
                        "mime_type": "text/markdown",
                    },
                    {
                        "external_id": "doc-b",
                        "path": "docs/b.md",
                        "revision": "r2",
                        "content": "updated second document",
                        "mime_type": "text/markdown",
                    },
                    {
                        "external_id": "doc-broken",
                        "path": "docs/broken.docx",
                        "revision": "r2",
                        "content": b"PK\x03\x04not-a-docx",
                        "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    },
                ],
                "revision": "r2",
                "delta_token": "cursor-r2",
                "complete": True,
            }
            recovered = {
                "records": [
                    {
                        "external_id": "doc-a",
                        "path": "docs/a.md",
                        "revision": "r3",
                        "content": "updated first document",
                        "mime_type": "text/markdown",
                    },
                    {
                        "external_id": "doc-b",
                        "path": "docs/b.md",
                        "revision": "r3",
                        "content": "updated second document",
                        "mime_type": "text/markdown",
                    },
                ],
                "revision": "r3",
                "delta_token": "cursor-r3",
                "complete": True,
            }
            with patch.object(
                accounts.catalog, "fetch", side_effect=[initial, attempted, recovered]
            ):
                first = accounts.dispatch(
                    "source_refresh",
                    {"source_id": attached["source_id"], "expected_generation": 0},
                    Principal(),
                )
                self.assertEqual(first["documents"], 2)
                self.assertEqual(first["revision"], "r1")
                with self.assertRaises(KnowledgeInputFailure) as failure:
                    accounts.dispatch(
                        "source_refresh",
                        {"source_id": attached["source_id"], "expected_generation": 1},
                        Principal(),
                    )
            self.assertEqual(failure.exception.stage, "document_parsing")
            self.assertEqual(failure.exception.reason_code, "invalid_document")
            inspect = knowledge.dispatch(
                "source_inspect", {"source_id": attached["source_id"]}, Principal()
            )
            self.assertEqual(inspect["state"]["generation"], 1)
            documents = knowledge.dispatch(
                "source_documents", {"source_id": attached["source_id"]}, Principal()
            )
            self.assertEqual(
                {row["path"] for row in documents["documents"]},
                {"docs/a.md", "docs/b.md"},
            )
            inventory = accounts.dispatch("source_accounts", {}, Principal())
            self.assertEqual(inventory["workspace"], "team")
            binding = next(
                row
                for row in inventory["bindings"]
                if row["source_id"] == attached["source_id"]
            )
            self.assertEqual(binding["indexed_revision"], "r1")
            self.assertEqual(binding["selection_label"], "Main")
            self.assertEqual(binding["selection_kind"], "repository")
            self.assertTrue(binding["capabilities"]["can_update_access"])
            self.assertFalse(binding["capabilities"]["can_edit_selection_scope"])
            self.assertFalse(binding["capabilities"]["can_edit_exclusions"])
            self.assertNotIn("selection_json", binding)
            self.assertEqual(binding["last_refresh_failure"]["stage"], "document_parsing")
            self.assertEqual(binding["last_refresh_failure"]["reason_code"], "invalid_document")
            self.assertEqual(binding["last_refresh_failure"]["path"], "docs/broken.docx")
            self.assertRegex(binding["last_refresh_failure"]["attempt_id"], r"^[0-9a-f]{32}$")
            with store._connection() as db:
                persisted = db.execute(
                    "SELECT provider_cursor,indexed_revision FROM source_account_bindings WHERE source_id=?",
                    (attached["source_id"],),
                ).fetchone()
            self.assertEqual(persisted["provider_cursor"], "cursor-r1")
            self.assertEqual(persisted["indexed_revision"], "r1")
            self.assertNotIn("not-a-docx", json.dumps(inventory))
            self.assertNotIn("cursor-r2", json.dumps(inventory))
            with patch.object(accounts.catalog, "fetch", return_value=recovered):
                retry = accounts.dispatch(
                    "source_refresh",
                    {"source_id": attached["source_id"], "expected_generation": 1},
                    Principal(),
                )
            self.assertEqual(retry["generation"], 2)
            self.assertEqual(retry["revision"], "r3")
            after_retry = accounts.dispatch("source_accounts", {}, Principal())
            binding_after_retry = next(
                row
                for row in after_retry["bindings"]
                if row["source_id"] == attached["source_id"]
            )
            self.assertNotIn("last_refresh_failure", binding_after_retry)

            original_sync = knowledge.sync_with_finalizer

            def race_with_successful_refresh(args, principal, finalizer):
                try:
                    return original_sync(args, principal, finalizer)
                except KnowledgeInputFailure:
                    def concurrent_finalizer(db, source_row, result):
                        db.execute(
                            "UPDATE source_account_bindings SET provider_cursor=?,indexed_revision=?,generation=?,state='active',last_attempt=?,last_success=?,last_error=NULL,updated_at=? WHERE source_id=? AND owner_key=?",
                            (
                                "concurrent-cursor",
                                "concurrent-revision",
                                source_row["generation"] + 1,
                                accounts.clock(),
                                accounts.clock(),
                                accounts.clock(),
                                attached["source_id"],
                                accounts._owner(Principal()),
                            ),
                        )

                    original_sync(
                        {
                            "source_id": attached["source_id"],
                            "expected_generation": 2,
                            "items": [
                                {
                                    "external_id": "doc-concurrent",
                                    "path": "docs/concurrent.md",
                                    "revision": "concurrent-r1",
                                    "content": "A concurrent refresh committed this source revision.",
                                    "mime_type": "text/markdown",
                                }
                            ],
                            "replace_missing": False,
                        },
                        principal,
                        concurrent_finalizer,
                    )
                    raise

            with (
                patch.object(accounts.catalog, "fetch", return_value=attempted),
                patch.object(
                    knowledge,
                    "sync_with_finalizer",
                    side_effect=race_with_successful_refresh,
                ),
                self.assertRaises(KnowledgeInputFailure),
            ):
                accounts.dispatch(
                    "source_refresh",
                    {"source_id": attached["source_id"], "expected_generation": 2},
                    Principal(),
                )
            with store._connection() as db:
                raced_binding = db.execute(
                    "SELECT provider_cursor,indexed_revision,generation,state,last_error FROM source_account_bindings WHERE source_id=?",
                    (attached["source_id"],),
                ).fetchone()
            raced_source = knowledge.dispatch(
                "source_inspect",
                {"source_id": attached["source_id"]},
                Principal(),
            )["state"]
            self.assertEqual(raced_source["generation"], 3)
            self.assertEqual(raced_binding["generation"], 3)
            self.assertEqual(raced_binding["provider_cursor"], "concurrent-cursor")
            self.assertEqual(raced_binding["indexed_revision"], "concurrent-revision")
            self.assertEqual(raced_binding["state"], "active")
            self.assertIsNone(raced_binding["last_error"])

    def test_rclone_pairing_reports_engine_remaining_time_and_expiry_state(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            fake_bin = fake_rclone_bin(root)
            with patch.dict(
                os.environ,
                {
                    "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "data"),
                    "PALIMPSEST_RCLONE_EXECUTABLE": "rclone",
                    "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                },
            ):
                store = MemoryStore(self)
                accounts = SourceAccounts(store, KnowledgeStub(store), config)
                with patch("palimpsest.knowledge_accounts.time.monotonic", return_value=100.0):
                    begun = accounts.dispatch(
                        "source_authorize", {"provider": "google_drive"}, Principal()
                    )
                self.assertEqual(begun["pairing_expires_in_ms"], 600_000)

                with patch("palimpsest.knowledge_accounts.time.monotonic", return_value=100.125):
                    pending = accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": begun["authorization_id"]},
                        Principal(),
                    )
                self.assertEqual(pending["state"], "client_authorize_required")
                self.assertEqual(pending["pairing_expires_in_ms"], 599_875)

                with patch("palimpsest.knowledge_accounts.time.monotonic", return_value=700.001):
                    expired = accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": begun["authorization_id"]},
                        Principal(),
                    )
                self.assertEqual(
                    expired,
                    {
                        "authorization_id": begun["authorization_id"],
                        "provider": "google_drive",
                        "state": "expired",
                    },
                )

                with self.assertRaisesRegex(AccountError, "unavailable"):
                    accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": begun["authorization_id"]},
                        Principal(),
                    )

    def test_gitlab_device_flow_discloses_real_broad_scopes_and_requires_supported_cli(
        self,
    ):
        from palimpsest.knowledge_accounts import GitLabDeviceLogin

        login = GitLabDeviceLogin("/tmp/unused", device_supported=False)
        self.assertFalse(login.supports_device())
        with self.assertRaisesRegex(AccountError, "does not support device"):
            login.begin(Principal())
        self.assertEqual(
            GitLabDeviceLogin.SCOPES,
            ("openid", "profile", "read_user", "write_repository", "api"),
        )
        self.assertIn("broad API access", GitLabDeviceLogin.WARNING)
        self.assertIn("write", GitLabDeviceLogin.WARNING)

    def test_gitlab_authorize_capability_tracks_device_capable_executable(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            store = MemoryStore(self)
            with patch.dict(os.environ, {"PALIMPSEST_GLAB_EXECUTABLE": "/opt/glab"}):
                with patch("shutil.which", return_value="/opt/glab"):
                    accounts = SourceAccounts(store, KnowledgeStub(store), config)
            accounts.gitlab_login._device_supported = True
            gitlab = next(
                row
                for row in accounts.dispatch("source_accounts", {}, Principal())[
                    "providers"
                ]
                if row["provider"] == "gitlab"
            )
            self.assertTrue(gitlab["capabilities"]["can_authorize"])
            self.assertEqual(gitlab["authorization_method"], "gitlab-cli-device")

    def test_gitlab_capability_probe_uses_disposable_private_home(self):
        import stat
        from unittest.mock import Mock, patch

        from palimpsest.knowledge_accounts import GitLabDeviceLogin

        with tempfile.TemporaryDirectory() as directory:
            Path(directory).chmod(0o2700)
            profile_root = Path(directory) / 'persistent-profiles'
            homes = []

            def help_probe(command, **kwargs):
                home = Path(kwargs['env']['HOME'])
                homes.append(home)
                self.assertTrue(home.is_dir())
                self.assertEqual(stat.S_IMODE(home.stat().st_mode), 0o700)
                self.assertEqual(kwargs['env']['GLAB_CONFIG_DIR'], str(home))
                self.assertEqual(kwargs['cwd'], str(home))
                self.assertEqual(command[1:], ['auth', 'login', '--help'])
                return SimpleNamespace(stdout=b'--device')

            spawn = Mock(side_effect=AssertionError('capability probe started authorization'))
            login = GitLabDeviceLogin(profile_root, run_factory=help_probe, popen_factory=spawn)
            with patch('tempfile.tempdir', directory):
                self.assertTrue(login.supports_device())
            self.assertEqual(len(homes), 1)
            self.assertEqual(homes[0].parent, Path(directory))
            self.assertFalse(homes[0].exists())
            self.assertFalse(profile_root.exists())
            spawn.assert_not_called()

    def test_gitlab_pending_flow_is_owner_bound_and_uses_an_isolated_config(self):
        import os
        from unittest.mock import patch

        from palimpsest.knowledge_accounts import GitLabDeviceLogin

        with tempfile.TemporaryDirectory() as tmp:
            captured = {}

            class Process:
                pid = os.getpid()

                def __init__(self):
                    read_fd, write_fd = os.pipe()
                    os.write(write_fd, b"https://gitlab.com/oauth/device ABCD1234")
                    os.close(write_fd)
                    self.stdout = os.fdopen(read_fd, "rb", buffering=0)

                def poll(self):
                    return None

            def popen(command, **kwargs):
                captured["command"] = command
                captured.update(kwargs)
                return Process()

            login = GitLabDeviceLogin(
                Path(tmp) / "profiles",
                executable="/opt/glab",
                popen_factory=popen,
                device_supported=True,
            )
            with patch.dict(
                os.environ,
                {"GITLAB_TOKEN": "ambient-secret", "GLAB_CONFIG_DIR": "/ambient",
                 "OPENAI_API_KEY": "engine-only-key", "DATABASE_URL": "engine-only-db",
                 "SSH_AUTH_SOCK": "/engine-only-agent"},
            ):
                pending = login.begin(Principal())
            self.assertEqual(pending["state"], "pending")
            self.assertGreater(pending["authorization_expires_in_ms"], 0)
            self.assertLessEqual(pending["authorization_expires_in_ms"], 600_000)
            self.assertEqual(pending["user_code"], "ABCD1234")
            self.assertEqual(
                pending["verification_uri"], "https://gitlab.com/oauth/device"
            )
            self.assertIn("write_repository", pending["scopes"])
            self.assertNotIn("GITLAB_TOKEN", captured["env"])
            self.assertNotIn("OPENAI_API_KEY", captured["env"])
            self.assertNotIn("DATABASE_URL", captured["env"])
            self.assertNotIn("SSH_AUTH_SOCK", captured["env"])
            self.assertEqual(captured["env"]["HOME"], captured["env"]["GLAB_CONFIG_DIR"])
            self.assertNotEqual(captured["env"]["GLAB_CONFIG_DIR"], "/ambient")
            self.assertEqual(captured["command"][-7:], [
                "/opt/glab", "auth", "login", "--hostname", "gitlab.com",
                "--device", "--insecure-storage",
            ])
            other = SimpleNamespace(agent="bob", deployment="test", workspace="team")
            self.assertEqual(
                login.poll(other, pending["authorization_id"])["state"], "not_started"
            )
            login.jobs["team\x1falice\x1ftest"]["process"].stdout.close()

    def test_gitlab_concurrent_begin_starts_only_one_device_process(self):
        import threading
        import time

        from palimpsest.knowledge_accounts import GitLabDeviceLogin

        with tempfile.TemporaryDirectory() as tmp:
            first_spawned = threading.Event()
            release_spawn = threading.Event()
            second_entered = threading.Event()
            spawn_count = []
            results = []

            class Process:
                stdout = None

                def poll(self):
                    return None

            def popen(*_args, **_kwargs):
                spawn_count.append(1)
                if len(spawn_count) == 1:
                    first_spawned.set()
                    if not release_spawn.wait(2):
                        raise AssertionError("test did not release first process start")
                return Process()

            login = GitLabDeviceLogin(
                Path(tmp) / "profiles",
                popen_factory=popen,
                device_supported=True,
            )

            def begin(is_second=False):
                if is_second:
                    second_entered.set()
                try:
                    results.append(login.begin(Principal()))
                except AccountError as exc:
                    results.append(exc)

            first = threading.Thread(target=begin)
            second = threading.Thread(target=begin, kwargs={"is_second": True})
            first.start()
            self.assertTrue(first_spawned.wait(2))
            second.start()
            self.assertTrue(second_entered.wait(2))
            time.sleep(0.05)
            release_spawn.set()
            first.join(2)
            second.join(2)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(len(spawn_count), 1)
            self.assertEqual(len(results), 2)
            self.assertEqual(sum(isinstance(row, dict) for row in results), 1)
            self.assertEqual(sum(isinstance(row, AccountError) for row in results), 1)
            self.assertEqual(len(login.jobs), 1)

    def test_gitlab_token_resolution_refreshes_in_private_profile(self):
        import hashlib
        from unittest.mock import patch

        from palimpsest.knowledge_accounts import GitLabDeviceLogin, KnowledgeAccounts

        with tempfile.TemporaryDirectory() as tmp:
            owner = KnowledgeAccounts.owner_key(Principal())
            profile_id = "a" * 32
            profile = (
                Path(tmp) / hashlib.sha256(owner.encode()).hexdigest() / profile_id
            )
            profile.mkdir(parents=True, mode=0o700)
            profile.chmod(0o700)
            commands = []

            def run(command, **kwargs):
                commands.append((command, kwargs))
                if command[1:3] == ["api", "user"]:
                    return SimpleNamespace(stdout=b"", stderr=b"")
                return SimpleNamespace(
                    stdout=b"",
                    stderr=(
                        "✓ Logged in to gitlab.com as synthetic-user (configuration)\n"
                        "✓ Token found in configuration file (plaintext): "
                        "glpat-synthetic-value\n"
                    ).encode(),
                )

            login = GitLabDeviceLogin(
                Path(tmp),
                executable="/opt/glab",
                run_factory=run,
                device_supported=True,
            )
            with patch.dict(
                "os.environ",
                {"GITLAB_TOKEN": "ambient-secret", "GLAB_CONFIG_DIR": "/ambient"},
            ):
                token = login.resolve_token("glab:" + profile_id, Principal())
            self.assertEqual(token, "glpat-synthetic-value")
            self.assertEqual(commands[0][0][1:3], ["api", "user"])
            self.assertEqual(commands[1][0][1:3], ["auth", "status"])
            self.assertEqual(commands[1][0][-1], "--show-token")
            self.assertEqual(commands[1][1]["stdout"], subprocess.DEVNULL)
            self.assertEqual(commands[1][1]["stderr"], subprocess.PIPE)
            self.assertEqual(commands[0][1]["env"]["GLAB_CONFIG_DIR"], str(profile))
            self.assertEqual(commands[1][1]["env"]["GLAB_CONFIG_DIR"], str(profile))
            self.assertNotIn("GITLAB_TOKEN", commands[0][1]["env"])
            self.assertNotIn("GITLAB_TOKEN", commands[1][1]["env"])
            other = SimpleNamespace(agent="bob", deployment="test", workspace="team")
            self.assertIsNone(login.resolve_token("glab:" + profile_id, other))

            import io
            from contextlib import redirect_stderr, redirect_stdout

            def failed_status(command, **kwargs):
                if command[1:3] == ["api", "user"]:
                    return SimpleNamespace(stdout=b"", stderr=b"")
                return SimpleNamespace(
                    stdout=b"stdout-private-payload",
                    stderr=b"stderr-private-diagnostic",
                )

            login.run_factory = failed_status
            captured_out, captured_err = io.StringIO(), io.StringIO()
            with redirect_stdout(captured_out), redirect_stderr(captured_err):
                self.assertIsNone(login.resolve_token("glab:" + profile_id, Principal()))
            self.assertEqual(captured_out.getvalue(), "")
            self.assertEqual(captured_err.getvalue(), "")

    def test_gitlab_failed_or_replaced_job_closes_pipe_and_removes_profile(self):
        import os
        import time

        from palimpsest.knowledge_accounts import GitLabDeviceLogin, KnowledgeAccounts

        for action in ("poll", "replace"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "profiles"
                profile = root / "old"
                profile.mkdir(parents=True)
                (profile / "config.yml").write_text("private expired credential")
                read_fd, write_fd = os.pipe()
                os.close(write_fd)
                output = os.fdopen(read_fd, "rb", buffering=0)
                process = SimpleNamespace(stdout=output, poll=lambda: 1)
                login = GitLabDeviceLogin(
                    root,
                    device_supported=True,
                    popen_factory=lambda *a, **kw: SimpleNamespace(
                        stdout=None, poll=lambda: None
                    ),
                )
                key = KnowledgeAccounts.owner_key(Principal())
                login.jobs[key] = {
                    "process": process,
                    "profile_dir": str(profile),
                    "started": time.monotonic(),
                    "output": bytearray(),
                    "authorization_id": "gitlab:old",
                }
                if action == "poll":
                    self.assertEqual(login.poll(Principal(), "gitlab:old")["state"], "failed")
                    self.assertNotIn(key, login.jobs)
                else:
                    self.assertEqual(login.begin(Principal())["state"], "pending")
                self.assertTrue(output.closed)
                self.assertFalse(profile.exists())

    def test_onedrive_browser_authorization_availability_uses_microsoft_oauth_config(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            store = MemoryStore(self)
            accounts = SourceAccounts(store, KnowledgeStub(store), config)
            principal = Principal()
            with patch.object(
                accounts.microsoft_login,
                "status",
                return_value={
                    "configured": True,
                    "authorization_method": "microsoft-device-code",
                    "tenant": "common",
                },
            ) as status:
                inventory = accounts.dispatch("source_accounts", {}, principal)
            provider = next(
                row for row in inventory["providers"] if row["provider"] == "onedrive"
            )
            self.assertTrue(provider["capabilities"]["can_authorize"])
            self.assertTrue(provider["capabilities"]["can_configure"])
            self.assertEqual(
                provider["authorization_method"], "microsoft-device-code"
            )
            self.assertEqual(provider["configuration"]["tenant"], "common")
            status.assert_called_once_with(principal)

    def test_first_google_attach_initializes_knowledge_atomically_on_real_store(self):
        import os
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit

        from palimpsest.google_source_oauth import DRIVE_SCOPE
        from palimpsest.knowledge_connectors import GoogleDriveClient
        from palimpsest.knowledge_sources import KnowledgeSources
        from palimpsest.store import Store

        for fail_during_binding in (False, True):
            with self.subTest(fail_during_binding=fail_during_binding):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    config = root / "accounts.json"
                    config.write_text('{"accounts":[]}')
                    config.chmod(0o600)
                    store = Store(
                        root / "knowledge.db", namespace="test", workspace="team"
                    )
                    knowledge = KnowledgeSources(store)
                    with patch.dict(
                        os.environ,
                        {
                            "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(
                                root / "source-accounts"
                            )
                        },
                    ):
                        accounts = SourceAccounts(store, knowledge, config)

                        def knowledge_initialized(store):
                            with store._connection() as db:
                                return bool(
                                    db.execute(
                                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_schema'"
                                    ).fetchone()
                                )

                        self.assertFalse(knowledge_initialized(store))
                        accounts.google_login.configure(
                            Principal(),
                            "fixture.apps.googleusercontent.com",
                            "fixture-client-secret-12345",
                            "https://drive.example.test/auth/source/google/callback",
                        )
                        pending = accounts.dispatch(
                            "source_authorize",
                            {"provider": "google_drive"},
                            Principal(),
                        )
                        state = parse_qs(urlsplit(pending["authorization_uri"]).query)[
                            "state"
                        ][0]
                        with (
                            patch.object(
                                accounts.google_login,
                                "_exchange",
                                return_value={
                                    "access_token": "synthetic-access-token",
                                    "refresh_token": "synthetic-refresh-token",
                                    "token_type": "Bearer",
                                    "expires_in": 3600,
                                    "scope": DRIVE_SCOPE,
                                },
                            ),
                            patch.object(
                                GoogleDriveClient,
                                "_json",
                                return_value=(
                                    {
                                        "user": {
                                            "permissionId": "drive-user-1001",
                                            "emailAddress": "maya.chen@example.org",
                                        }
                                    },
                                    {},
                                ),
                            ),
                        ):
                            completed = accounts.google_login.complete(
                                Principal(),
                                pending["authorization_id"],
                                "synthetic-code",
                                state,
                            )
                        with patch.object(
                            GoogleDriveClient,
                            "_json",
                            return_value=(
                                {
                                    "files": [
                                        {
                                            "id": "fresh-drive-file",
                                            "name": "Reviewed.txt",
                                            "mimeType": "text/plain",
                                            "size": "8000001",
                                        }
                                    ]
                                },
                                {},
                            ),
                        ):
                            listed = accounts.dispatch(
                                "source_browse",
                                {
                                    "account_id": completed["account_id"],
                                    "kind": "items",
                                },
                                Principal(),
                            )
                        self.assertTrue(listed["enumeration_complete"])
                        self.assertEqual(listed["returned_count"], 1)
                        self.assertEqual(
                            listed["selections"][0]["mime_type"], "text/plain"
                        )
                        self.assertEqual(listed["selections"][0]["size_bytes"], 8_000_001)
                        self.assertFalse(knowledge_initialized(store))
                        selection_id = listed["selections"][0]["selection_id"]
                        attach = {
                            "account_id": completed["account_id"],
                            "selection_id": selection_id,
                        }
                        if fail_during_binding:
                            with (
                                patch(
                                    "palimpsest.source_refresh.register_refresh_job",
                                    side_effect=RuntimeError(
                                        "synthetic binding failure"
                                    ),
                                ),
                                self.assertRaises(RuntimeError),
                            ):
                                accounts.dispatch("source_attach", attach, Principal())
                            self.assertFalse(knowledge_initialized(store))
                            with store._connection() as db:
                                self.assertFalse(
                                    db.execute(
                                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_sources'"
                                    ).fetchone()
                                )
                                self.assertEqual(
                                    db.execute(
                                        "SELECT count(*) FROM source_account_bindings"
                                    ).fetchone()[0],
                                    0,
                                )
                        else:
                            attached = accounts.dispatch(
                                "source_attach", attach, Principal()
                            )
                            self.assertTrue(knowledge_initialized(store))
                            with store._connection() as db:
                                knowledge._ready(db)
                                source = db.execute(
                                    "SELECT provider FROM knowledge_sources WHERE id=?",
                                    (attached["source_id"],),
                                ).fetchone()
                                binding = db.execute(
                                    "SELECT selection_id FROM source_account_bindings WHERE source_id=?",
                                    (attached["source_id"],),
                                ).fetchone()
                                document_count = db.execute(
                                    "SELECT count(*) FROM knowledge_documents WHERE source_id=?",
                                    (attached["source_id"],),
                                ).fetchone()[0]
                            self.assertEqual(source["provider"], "google_drive")
                            self.assertEqual(binding["selection_id"], selection_id)
                            self.assertEqual(document_count, 0)

    def test_google_oauth_drive_selection_attach_and_refresh_stay_owner_scoped(self):
        import os
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlsplit

        from palimpsest.google_source_oauth import DRIVE_SCOPE
        from palimpsest.knowledge_connectors import GoogleDriveClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            store = MemoryStore(self)
            with store._connection(write=True) as db:
                db.execute(
                    "CREATE TABLE knowledge_sources(id TEXT PRIMARY KEY,state TEXT,generation INTEGER)"
                )
                db.execute(
                    "CREATE TABLE knowledge_documents(source_id TEXT,state TEXT,external_id TEXT,path TEXT)"
                )
            knowledge = KnowledgeStub(store)
            with patch.dict(
                os.environ,
                {"PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "data")},
            ):
                accounts = SourceAccounts(store, knowledge, config)
                configured = accounts.google_login.configure(
                    Principal(),
                    "fixture.apps.googleusercontent.com",
                    "fixture-client-secret-12345",
                    "https://drive.example.test/auth/source/google/callback",
                )
                self.assertTrue(configured["configured"])
                self.assertNotIn("client_secret", json.dumps(configured))
                pending = accounts.dispatch(
                    "source_authorize", {"provider": "google_drive"}, Principal()
                )
                state = parse_qs(urlsplit(pending["authorization_uri"]).query)["state"][
                    0
                ]
                with (
                    patch.object(
                        accounts.google_login,
                        "_exchange",
                        return_value={
                            "access_token": "google-access-token",
                            "refresh_token": "google-refresh-token",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": DRIVE_SCOPE,
                        },
                    ),
                    patch.object(
                        GoogleDriveClient,
                        "_json",
                        return_value=(
                            {
                                "user": {
                                    "permissionId": "drive-user-1001",
                                    "emailAddress": "maya.chen@example.org",
                                }
                            },
                            {},
                        ),
                    ),
                ):
                    completed = accounts.google_login.complete(
                        Principal(),
                        pending["authorization_id"],
                        "synthetic-code",
                        state,
                    )
                account_id = completed["account_id"]
                profile = accounts._profile(account_id, accounts._owner(Principal()))
                injected_vault_reader = SourceAccounts(
                    store,
                    knowledge,
                    config,
                    credential_resolver=lambda _ref, _principal: None,
                )
                self.assertEqual(
                    injected_vault_reader.credential_resolver(
                        profile.credential_ref, Principal()
                    ),
                    "google-access-token",
                )
                injected_plain_reader = SourceAccounts(
                    store,
                    knowledge,
                    config,
                    credential_resolver=lambda _ref, _principal: "operator-plain-token",
                )
                self.assertEqual(
                    injected_plain_reader.credential_resolver(
                        "operator-ref", Principal()
                    ),
                    "operator-plain-token",
                )
                inventory = accounts.dispatch("source_accounts", {}, Principal())
                account = next(
                    row
                    for row in inventory["accounts"]
                    if row["account_id"] == account_id
                )
                provider = next(
                    row
                    for row in inventory["providers"]
                    if row["provider"] == "google_drive"
                )
                self.assertTrue(account["capabilities"]["can_browse"])
                self.assertTrue(provider["capabilities"]["can_configure"])
                self.assertTrue(provider["capabilities"]["can_authorize"])
                self.assertNotIn("google-access-token", json.dumps(inventory))

                def drive_response(url, headers=None, max_bytes=None):
                    if "pageToken" in url:
                        return {
                            "files": [
                                {
                                    "id": "nested-file-id",
                                    "name": "nested.txt",
                                    "mimeType": "text/plain",
                                }
                            ]
                        }, {}
                    if "folder-id" in url:
                        return {
                            "files": [
                                {
                                    "id": "nested-file-id",
                                    "name": "nested.txt",
                                    "mimeType": "text/plain",
                                }
                            ]
                        }, {}
                    return {
                        "files": [
                            {
                                "id": "folder-id",
                                "name": "Docs",
                                "mimeType": "application/vnd.google-apps.folder",
                            },
                            {
                                "id": "file-id",
                                "name": "brief.txt",
                                "mimeType": "text/plain",
                            },
                        ]
                    }, {}

                with patch.object(
                    GoogleDriveClient, "_json", side_effect=drive_response
                ):
                    root_listing = accounts.dispatch(
                        "source_browse",
                        {"account_id": account_id, "kind": "items"},
                        Principal(),
                    )
                    self.assertNotIn("folder-id", json.dumps(root_listing))
                    self.assertNotIn("file-id", json.dumps(root_listing))
                    folder = next(
                        row
                        for row in root_listing["selections"]
                        if row["kind"] == "folder"
                    )
                    nested_listing = accounts.dispatch(
                        "source_browse",
                        {
                            "account_id": account_id,
                            "kind": "items",
                            "parent_selection_id": folder["selection_id"],
                        },
                        Principal(),
                    )
                self.assertEqual(nested_listing["selections"][0]["label"], "nested.txt")
                self.assertNotIn("nested-file-id", json.dumps(nested_listing))
                self.assertEqual(knowledge.synced, [])
                file_selection = next(
                    row for row in root_listing["selections"] if row["kind"] == "file"
                )
                attached = accounts.dispatch(
                    "source_attach",
                    {
                        "account_id": account_id,
                        "selection_id": file_selection["selection_id"],
                    },
                    Principal(),
                )

                def refresh_metadata(url, headers=None, max_bytes=None):
                    return {
                        "id": "file-id",
                        "name": "brief.txt",
                        "mimeType": "text/plain",
                        "version": "3",
                        "capabilities": {"canDownload": True},
                    }, {}

                file_record = {
                    "source_key": "google_drive",
                    "external_id": "file-id",
                    "revision": "3",
                    "content": b"reviewed file bytes",
                    "mime_type": "text/plain",
                    "title": "brief.txt",
                    "url": None,
                    "modified_at": None,
                    "acl": [
                        {"agent": "alice", "deployment": "test", "workspace": "team"}
                    ],
                    "deleted": False,
                    "metadata": {},
                }
                profile = accounts._profile(account_id, accounts._owner(Principal()))
                with accounts.vault._locked():
                    vault_data = accounts.vault._load()
                    token_bundle = json.loads(
                        vault_data[profile.credential_ref]["token"]
                    )
                    token_bundle["expires_at"] = 0
                    vault_data[profile.credential_ref]["token"] = json.dumps(
                        token_bundle, separators=(",", ":")
                    )
                    accounts.vault._save(vault_data)

                observed = {}

                def capture_file(client, metadata, export_mime):
                    observed["access_token"] = client._token
                    return file_record

                with (
                    patch.object(
                        accounts.google_login,
                        "_exchange",
                        return_value={
                            "access_token": "google-access-token-refreshed",
                            "expires_in": 3600,
                        },
                    ),
                    patch.object(
                        GoogleDriveClient, "_json", side_effect=refresh_metadata
                    ),
                    patch.object(
                        GoogleDriveClient,
                        "_drive_file",
                        autospec=True,
                        side_effect=capture_file,
                    ),
                ):
                    refreshed = accounts.dispatch(
                        "source_refresh",
                        {"source_id": attached["source_id"], "expected_generation": 0},
                        Principal(),
                    )
                self.assertEqual(refreshed["new_chunks"], 1)
                self.assertEqual(
                    observed["access_token"], "google-access-token-refreshed"
                )
                self.assertEqual(
                    knowledge.synced[-1]["items"][0]["content"], b"reviewed file bytes"
                )
                receipt = knowledge.registered[-1][0]
                self.assertEqual(receipt["provider"], "google_drive")
                self.assertEqual(receipt["method"], "google-oauth2-pkce")
                self.assertTrue(receipt["credential_ref"].startswith("vault:"))
                self.assertNotIn("google-access-token", json.dumps(receipt))

    def test_onedrive_cli_completion_is_owner_bound_one_use_and_private(self):
        import os
        import stat
        from unittest.mock import patch

        from palimpsest.knowledge_connectors import OneDriveClient

        token = {
            "access_token": "access-value",
            "token_type": "Bearer",
            "refresh_token": "refresh-value",
            "expiry": "2027-01-01T00:00:00Z",
            "expires_in": 3600,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            fake_bin = fake_rclone_bin(root)
            store = MemoryStore(self)
            knowledge = KnowledgeStub(store)
            with patch.dict(
                os.environ,
                {
                    "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "data"),
                    "PALIMPSEST_RCLONE_EXECUTABLE": "rclone",
                    "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                },
            ):
                accounts = SourceAccounts(store, knowledge, config)
                begun = accounts.dispatch(
                    "source_authorize", {"provider": "onedrive"}, Principal()
                )
                self.assertEqual(begun["state"], "client_authorize_required")
                self.assertIn("rclone authorize", begun["command"])
                import shlex

                self.assertEqual(
                    shlex.split(begun["command"]),
                    [
                        "rclone",
                        "authorize",
                        "onedrive",
                        "--onedrive-access-scopes",
                        "Files.Read offline_access",
                    ],
                )
                self.assertEqual(begun["expires_in"], 600)
                self.assertEqual(
                    accounts.dispatch(
                        "source_authorization",
                        {"authorization_id": begun["authorization_id"]},
                        Principal(),
                    )["state"],
                    "client_authorize_required",
                )
                other = SimpleNamespace(
                    agent="bob", deployment="test", workspace="team"
                )
                with patch.object(
                    OneDriveClient,
                    "_json",
                    return_value=({"id": "drive-opaque", "driveType": "personal"}, {}),
                ):
                    with self.assertRaises(AccountError):
                        accounts.complete_authorization(
                            other, begun["authorization_id"], json.dumps(token)
                        )
                    failed_first = accounts.dispatch(
                        "source_authorize", {"provider": "onedrive"}, Principal()
                    )
                    with (
                        patch.object(
                            accounts,
                            "_ensure_schema",
                            side_effect=RuntimeError("schema unavailable"),
                        ),
                        self.assertRaises(RuntimeError),
                    ):
                        accounts.complete_authorization(
                            Principal(),
                            failed_first["authorization_id"],
                            json.dumps(token),
                        )
                    profile_dir = root / "data" / "rclone-profiles"
                    self.assertEqual(list(profile_dir.glob("*.conf")), [])
                    malformed = accounts.dispatch(
                        "source_authorize", {"provider": "onedrive"}, Principal()
                    )
                    with self.assertRaises(AccountError):
                        accounts.complete_authorization(
                            Principal(),
                            malformed["authorization_id"],
                            json.dumps(token),
                            provider_metadata=[],
                        )
                    # A newer explicit start supersedes the old unclaimed
                    # code instead of accumulating pending authorizations.
                    with self.assertRaises(AccountError):
                        accounts.dispatch(
                            "source_authorization",
                            {"authorization_id": begun["authorization_id"]},
                            Principal(),
                        )
                    begun = accounts.dispatch(
                        "source_authorize", {"provider": "onedrive"}, Principal()
                    )
                    completed = accounts.complete_authorization(
                        Principal(), begun["authorization_id"], json.dumps(token)
                    )
                    self.assertEqual(completed["state"], "connected")
                    with self.assertRaises(AccountError):
                        accounts.complete_authorization(
                            Principal(), begun["authorization_id"], json.dumps(token)
                        )
                profile = accounts._profile(
                    completed["account_id"], accounts._owner(Principal())
                )
                profile_path = Path(profile.config_path)
                self.assertTrue(profile_path.is_file())
                self.assertEqual(stat.S_IMODE(profile_path.stat().st_mode), 0o600)
                stored_config = profile_path.read_text(encoding="utf-8")
                self.assertIn("access-value", stored_config)
                self.assertNotIn(
                    "access-value", json.dumps(accounts._accounts(Principal()))
                )
                with store._connection() as db:
                    row = db.execute(
                        "SELECT credential_ref,external_account_id FROM source_account_profiles WHERE account_id=?",
                        (completed["account_id"],),
                    ).fetchone()
                self.assertEqual(row["external_account_id"], "drive-opaque")
                self.assertTrue(row["credential_ref"].startswith("rclone:"))
                self.assertNotIn("access-value", row["credential_ref"])

    def test_onedrive_token_expires_in_derives_refresh_expiry(self):
        import configparser
        import os
        from unittest.mock import patch

        from palimpsest.knowledge_connectors import OneDriveClient

        token = {
            "access_token": "access-value",
            "token_type": "Bearer",
            "refresh_token": "refresh-value",
            "expires_in": 3600,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            fake_bin = fake_rclone_bin(root)
            store = MemoryStore(self)
            knowledge = KnowledgeStub(store)
            with patch.dict(
                os.environ,
                {
                    "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "data"),
                    "PALIMPSEST_RCLONE_EXECUTABLE": "rclone",
                    "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                },
            ):
                accounts = SourceAccounts(store, knowledge, config)
                begun = accounts.dispatch(
                    "source_authorize", {"provider": "onedrive"}, Principal()
                )
                with patch.object(
                    OneDriveClient,
                    "_json",
                    return_value=({"id": "drive", "driveType": "personal"}, {}),
                ):
                    completed = accounts.complete_authorization(
                        Principal(), begun["authorization_id"], json.dumps(token)
                    )
                profile = accounts._profile(
                    completed["account_id"], accounts._owner(Principal())
                )
                parser = configparser.ConfigParser(interpolation=None)
                parser.read(profile.config_path)
                stored = json.loads(parser["palimpsest"]["token"])
                self.assertTrue(stored["expiry"].endswith("Z"))
                self.assertIn("expires_in", stored)

    def test_cli_provider_refresh_without_rclone_preserves_indexed_evidence(self):
        import os
        from unittest.mock import patch

        from palimpsest.knowledge_sources import KnowledgeSources
        from palimpsest.store import Store

        provider_cases = (
            ("onedrive", "onedrive-cli-oauth"),
            ("google_drive", "google-drive-cli-oauth"),
        )
        for provider, authorization_method in provider_cases:
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = root / "accounts.json"
                config.write_text(
                    json.dumps(
                        {
                            "accounts": [
                                {
                                    "account_id": f"{provider}-account",
                                    "provider": provider,
                                    "owner_key": "team\x1falice\x1ftest",
                                    "external_account_id": "synthetic-account",
                                    "credential_ref": "fixture:opaque-reference",
                                    "authorization_method": authorization_method,
                                    "state": "connected",
                                    "config_path": str(root / "rclone.conf"),
                                    "remote": "palimpsest",
                                    "selections": [
                                        {
                                            "selection_id": "root-selection",
                                            "kind": "folder",
                                            "label": "Root",
                                            "path": "",
                                        }
                                    ],
                                }
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
                config.chmod(0o600)
                store = Store(root / "knowledge.db", namespace="test", workspace="team")
                knowledge = KnowledgeSources(store)
                knowledge.initialize()
                missing_rclone = root / "missing-rclone"
                with patch.dict(
                    os.environ,
                    {
                        "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(
                            root / "source-accounts"
                        ),
                        "PALIMPSEST_RCLONE_EXECUTABLE": str(missing_rclone),
                    },
                ):
                    accounts = SourceAccounts(
                        store,
                        knowledge,
                        config,
                        credential_resolver=lambda _ref, _principal: "fixture-token",
                    )
                    attached = accounts.dispatch(
                        "source_attach",
                        {
                            "account_id": f"{provider}-account",
                            "selection_id": "root-selection",
                        },
                        Principal(),
                    )
                    seeded_fetch = {
                        "records": [
                            {
                                "external_id": "preserved-document",
                                "path": "guide.md",
                                "title": "Guide",
                                "mime": "text/markdown",
                                "revision": "provider-rev-1",
                                "content": "Keep this indexed evidence until a provider refresh succeeds.",
                            }
                        ],
                        "revision": "provider-rev-1",
                        "complete": True,
                    }
                    with patch.object(
                        accounts.catalog, "fetch", return_value=seeded_fetch
                    ):
                        indexed = accounts.dispatch(
                            "source_refresh",
                            {
                                "source_id": attached["source_id"],
                                "expected_generation": 0,
                            },
                            Principal(),
                        )
                    self.assertEqual(indexed["revision"], "provider-rev-1")
                    source_id = attached["source_id"]

                    def evidence_snapshot(
                        current_store=store, current_source_id=source_id
                    ):
                        with current_store._connection() as db:
                            return (
                                dict(
                                    db.execute(
                                        "SELECT generation,state FROM knowledge_sources WHERE id=?",
                                        (current_source_id,),
                                    ).fetchone()
                                ),
                                dict(
                                    db.execute(
                                        "SELECT indexed_revision,generation,state FROM source_account_bindings WHERE source_id=?",
                                        (current_source_id,),
                                    ).fetchone()
                                ),
                                tuple(
                                    db.execute(
                                        "SELECT d.path,d.revision,d.state,c.content FROM knowledge_documents d JOIN knowledge_revisions r ON r.document_id=d.id AND r.state='active' JOIN knowledge_chunks c ON c.revision_id=r.id WHERE d.source_id=? AND d.state='active' ORDER BY c.ordinal LIMIT 1",
                                        (current_source_id,),
                                    ).fetchone()
                                ),
                            )

                    before = evidence_snapshot()
                    with self.assertRaisesRegex(
                        AccountError, "server rclone CLI is unavailable"
                    ):
                        accounts.dispatch(
                            "source_refresh",
                            {
                                "source_id": attached["source_id"],
                                "expected_generation": 1,
                            },
                            Principal(),
                        )
                    self.assertEqual(evidence_snapshot(), before)

    def test_onedrive_browse_uses_opaque_owner_bound_selection_ids(self):
        import os
        from unittest.mock import patch

        from palimpsest.knowledge_connectors import (
            OneDriveClient,
            RcloneDocumentConnector,
        )

        token = {
            "access_token": "access",
            "token_type": "Bearer",
            "refresh_token": "refresh",
            "expires_in": 3600,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "accounts.json"
            config.write_text('{"accounts":[]}')
            config.chmod(0o600)
            fake_bin = fake_rclone_bin(root)
            store = MemoryStore(self)
            knowledge = KnowledgeStub(store)
            with patch.dict(
                os.environ,
                {
                    "PALIMPSEST_SOURCE_ACCOUNTS_DATA_DIR": str(root / "data"),
                    "PALIMPSEST_RCLONE_EXECUTABLE": "rclone",
                    "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                },
            ):
                accounts = SourceAccounts(store, knowledge, config)
                begun = accounts.dispatch(
                    "source_authorize", {"provider": "onedrive"}, Principal()
                )
                with patch.object(
                    OneDriveClient,
                    "_json",
                    return_value=({"id": "drive", "driveType": "business"}, {}),
                ):
                    connected = accounts.complete_authorization(
                        Principal(), begun["authorization_id"], json.dumps(token)
                    )
                entries = [
                    {
                        "path": "Team Docs",
                        "name": "Team Docs",
                        "kind": "folder",
                        "size": None,
                    },
                    {
                        "path": "Team Docs/notes.md",
                        "name": "notes.md",
                        "kind": "file",
                        "size": 12,
                    },
                ]
                with patch.object(
                    RcloneDocumentConnector, "browse", return_value=entries
                ):
                    result = accounts.dispatch(
                        "source_browse",
                        {"account_id": connected["account_id"], "kind": "items"},
                        Principal(),
                    )
                    repeated = accounts.dispatch(
                        "source_browse",
                        {"account_id": connected["account_id"], "kind": "items"},
                        Principal(),
                    )
                    self.assertEqual(
                        [s["selection_id"] for s in repeated["selections"]],
                        [s["selection_id"] for s in result["selections"]],
                    )
                    entries[0]["name"] = "Team Documents"
                    entries[1]["name"] = "notes-renamed.md"
                    updated = accounts.dispatch(
                        "source_browse",
                        {"account_id": connected["account_id"], "kind": "items"},
                        Principal(),
                    )
                    self.assertEqual(
                        [s["selection_id"] for s in updated["selections"]],
                        [s["selection_id"] for s in result["selections"]],
                    )
                    self.assertEqual(
                        [s["label"] for s in updated["selections"]],
                        ["Team Documents", "notes-renamed.md"],
                    )
                self.assertEqual(
                    [row["kind"] for row in result["selections"]], ["folder", "file"]
                )
                self.assertTrue(result["enumeration_complete"])
                self.assertEqual(result["returned_count"], 2)
                self.assertIsNone(result["selections"][0]["mime_type"])
                self.assertIsNone(result["selections"][1]["mime_type"])
                self.assertEqual(result["selections"][1]["size_bytes"], 12)
                self.assertTrue(
                    all(
                        row["selection_id"].startswith("sel:")
                        for row in result["selections"]
                    )
                )
                self.assertNotIn(
                    "Team Docs",
                    json.dumps([row["selection_id"] for row in result["selections"]]),
                )
                with store._connection() as db:
                    self.assertEqual(
                        db.execute(
                            "SELECT count(*) FROM source_account_selections"
                        ).fetchone()[0],
                        2,
                    )
                    saved = db.execute(
                        "SELECT selection_json FROM source_account_selections WHERE owner_key=? ORDER BY label",
                        (accounts._owner(Principal()),),
                    ).fetchall()
                self.assertIn('"path":"Team Docs"', saved[0]["selection_json"])
                foreign = SimpleNamespace(
                    agent="bob", deployment="test", workspace="team"
                )
                with self.assertRaises(AccountError):
                    accounts.dispatch(
                        "source_browse",
                        {
                            "account_id": connected["account_id"],
                            "parent_selection_id": result["selections"][0][
                                "selection_id"
                            ],
                        },
                        foreign,
                    )
                second = accounts.dispatch(
                    "source_authorize", {"provider": "onedrive"}, Principal()
                )
                with patch.object(
                    OneDriveClient,
                    "_json",
                    return_value=({"id": "another-drive", "driveType": "business"}, {}),
                ):
                    second_account = accounts.complete_authorization(
                        Principal(), second["authorization_id"], json.dumps(token)
                    )
                with self.assertRaises(AccountError):
                    accounts.dispatch(
                        "source_browse",
                        {
                            "account_id": second_account["account_id"],
                            "parent_selection_id": result["selections"][0][
                                "selection_id"
                            ],
                        },
                        Principal(),
                    )

    def test_real_git_refresh_is_atomic_and_reuses_unchanged_chunks(self):
        from palimpsest.knowledge_sources import KnowledgeSources
        from palimpsest.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return (
                    subprocess.check_output(
                        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL
                    )
                    .decode()
                    .strip()
                )

            git("init", "-q")
            git("config", "user.email", "fixture@example.test")
            git("config", "user.name", "Fixture")
            (repo / "guide.md").write_text("Keep this unchanged evidence.\n")
            git("add", ".")
            git("commit", "-qm", "initial")
            config = root / "accounts.json"
            config.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "local",
                                "provider": "local_git",
                                "owner_key": "team\x1falice\x1ftest",
                                "external_account_id": "repository",
                                "repository_alias": "approved-repository",
                                "selections": [
                                    {
                                        "selection_id": "main",
                                        "kind": "repository",
                                        "label": "Main",
                                        "ref": "HEAD",
                                    }
                                ],
                            }
                        ],
                        "repositories": {"approved-repository": str(repo)},
                    }
                )
            )
            config.chmod(0o600)
            store = Store(root / "knowledge.db")
            knowledge = KnowledgeSources(store)
            knowledge.initialize()
            accounts = SourceAccounts(store, knowledge, config)
            attached = accounts.dispatch(
                "source_attach",
                {"account_id": "local", "selection_id": "main"},
                Principal(),
            )
            source_id = attached["source_id"]

            first = accounts.dispatch(
                "source_refresh",
                {"source_id": source_id, "expected_generation": 0},
                Principal(),
            )
            self.assertEqual(first["documents"], 1)
            self.assertEqual(first["embedding_calls"], 0)
            with store._connection() as db:
                original_id = db.execute(
                    "SELECT external_id FROM knowledge_documents WHERE source_id=? AND state='active'",
                    (source_id,),
                ).fetchone()[0]
            noop = accounts.dispatch(
                "source_refresh",
                {"source_id": source_id, "expected_generation": 1},
                Principal(),
            )
            self.assertEqual(noop["new_chunks"], 0)
            self.assertEqual(noop["embedding_calls"], 0)
            self.assertEqual(noop["changed_paths"], [])
            self.assertEqual(noop["changed_paths_total"], 0)

            (repo / "guide.md").rename(repo / "renamed.md")
            git("add", "-A")
            git("commit", "-qm", "rename")
            renamed = accounts.dispatch(
                "source_refresh",
                {"source_id": source_id, "expected_generation": 2},
                Principal(),
            )
            self.assertEqual(renamed["embedding_calls"], 0)
            self.assertGreaterEqual(renamed["reused_chunks"], 1)
            self.assertEqual(
                renamed["changed_paths"],
                [
                    {
                        "path": "renamed.md",
                        "status": "renamed",
                        "previous_path": "guide.md",
                    }
                ],
            )
            with store._connection() as db:
                row = db.execute(
                    "SELECT external_id,path FROM knowledge_documents WHERE source_id=? AND state='active'",
                    (source_id,),
                ).fetchone()
            self.assertEqual(row["external_id"], original_id)
            self.assertEqual(row["path"], "renamed.md")

            (repo / "renamed.md").unlink()
            git("add", "-A")
            git("commit", "-qm", "delete")
            deleted = accounts.dispatch(
                "source_refresh",
                {"source_id": source_id, "expected_generation": 3},
                Principal(),
            )
            self.assertEqual(deleted["withdrawn_documents"], 1)
            self.assertEqual(
                deleted["changed_paths"],
                [{"path": "renamed.md", "status": "removed"}],
            )
            inspected = knowledge.dispatch(
                "source_inspect", {"source_id": source_id}, Principal()
            )
            self.assertEqual(inspected["documents"], [])

    def test_configuration_is_read_only_and_owner_filtered(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "a1",
                                "provider": "github",
                                "owner_key": "team\x1falice\x1ftest",
                                "external_account_id": "repo",
                                "credential_ref": "vault:key",
                                "selections": [
                                    {
                                        "selection_id": "main",
                                        "kind": "repository",
                                        "label": "Main",
                                    }
                                ],
                            }
                        ]
                    }
                )
            )
            path.chmod(0o600)
            self_store = MemoryStore(self)
            service = SourceAccounts(self_store, KnowledgeStub(self_store), path)
            result = service.dispatch("source_accounts", {}, Principal())
            self.assertEqual(result["accounts"][0]["account_id"], "a1")
            self.assertEqual(
                result["accounts"][0]["identity"],
                {"state": "unavailable", "label": None},
            )
            self.assertEqual(
                result["accounts"][0]["selections"],
                [{"selection_id": "main", "label": "Main", "kind": "repository"}],
            )
            self.assertNotIn("credential_ref", json.dumps(result))
            self.assertIsNone(
                self_store.db.execute(
                    "SELECT name FROM sqlite_master WHERE name='source_account_bindings'"
                ).fetchone()
            )

    def test_attach_and_refresh_bind_pinned_git_revision_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return (
                    subprocess.check_output(
                        ["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL
                    )
                    .decode()
                    .strip()
                )

            git("init", "-q")
            git("config", "user.email", "fixture@example.test")
            git("config", "user.name", "Fixture")
            (repo / "doc.txt").write_text("source evidence\n")
            (repo / "guide.md").write_text("another source passage\n")
            (repo / "cover.png").write_bytes(b"\x89PNG\xff")
            git("add", ".")
            git("commit", "-qm", "initial")
            path = root / "accounts.json"
            path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "a1",
                                "provider": "local_git",
                                "owner_key": "team\x1falice\x1ftest",
                                "external_account_id": "repo",
                                "repository_alias": "repo",
                                "selections": [
                                    {
                                        "selection_id": "main",
                                        "kind": "repository",
                                        "label": "Main",
                                        "ref": "HEAD",
                                    }
                                ],
                            }
                        ],
                        "repositories": {"repo": str(repo)},
                    }
                )
            )
            path.chmod(0o600)
            self_store = MemoryStore(self)
            self_store.db.execute(
                "CREATE TABLE knowledge_documents(source_id TEXT,external_id TEXT,path TEXT,state TEXT)"
            )
            knowledge = KnowledgeStub(self_store)
            service = SourceAccounts(self_store, knowledge, path)
            attached = service.dispatch(
                "source_attach",
                {"account_id": "a1", "selection_id": "main"},
                Principal(),
            )
            self.assertEqual(attached["source_id"], "source-1")
            result = service.dispatch(
                "source_refresh",
                {"source_id": "source-1", "expected_generation": 0},
                Principal(),
            )
            self.assertEqual(result["generation"], 1)
            self.assertEqual(result["skipped_items"], 1)
            self.assertEqual(result["withdrawn_skipped_items"], 0)
            self.assertEqual(len(knowledge.synced[0]["items"]), 2)
            self.assertEqual(
                {item["content"] for item in knowledge.synced[0]["items"]},
                {b"source evidence\n", b"another source passage\n"},
            )
            self.assertEqual(
                result["not_indexed_items"],
                [
                    {
                        "path": "cover.png",
                        "stage": "eligibility",
                        "reason_code": "binary-or-invalid-utf8",
                    }
                ],
            )
            self.assertFalse(result["not_indexed_items_truncated"])
            binding = self_store.db.execute(
                "SELECT indexed_revision,generation FROM source_account_bindings WHERE source_id='source-1'"
            ).fetchone()
            self.assertEqual(binding["indexed_revision"], git("rev-parse", "HEAD"))
            self.assertEqual(binding["generation"], 1)

            git("mv", "doc.txt", "renamed.txt")
            (repo / "guide.md").write_text("edited source passage\n")
            git("add", "guide.md")
            git("commit", "-qm", "rename and edit source documents")
            incremental = service.dispatch(
                "source_refresh",
                {"source_id": "source-1", "expected_generation": 1},
                Principal(),
            )
            self.assertEqual(incremental["generation"], 2)
            self.assertEqual(incremental["changed_paths_total"], 2)
            self.assertEqual(
                incremental["changed_paths"],
                [
                    {"path": "guide.md", "status": "modified"},
                    {
                        "path": "renamed.txt",
                        "status": "renamed",
                        "previous_path": "doc.txt",
                    },
                ],
            )
            self.assertFalse(incremental["changed_paths_truncated"])

    def test_config_requires_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text('{"accounts":[]}')
            path.chmod(0o644)
            with self.assertRaisesRegex(AccountError, "mode 0600"):
                store = MemoryStore(self)
                SourceAccounts(store, KnowledgeStub(store), path)


class CredentialVaultTests(unittest.TestCase):
    def test_owner_bound_file_vault_is_private_and_unreadable_to_other_principals(self):
        from palimpsest.knowledge_accounts import FileCredentialVault

        with tempfile.TemporaryDirectory() as tmp:
            vault = FileCredentialVault(Path(tmp) / "private" / "credentials.json")
            ref = vault.store(Principal(), "secret-token", {"provider": "github"})
            self.assertEqual(vault.resolve(ref, Principal()), "secret-token")
            other = SimpleNamespace(agent="bob", deployment="test", workspace="team")
            self.assertIsNone(vault.resolve(ref, other))
            self.assertEqual(Path(vault.path).stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(vault.path).parent.stat().st_mode & 0o777, 0o700)

    def test_missing_vault_reference_is_reported_as_reauthentication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.json"
            path.write_text(
                json.dumps(
                    {
                        "accounts": [
                            {
                                "account_id": "gh",
                                "provider": "github",
                                "owner_key": "team\x1falice\x1ftest",
                                "credential_ref": "vault:missing",
                                "selections": [],
                            }
                        ]
                    }
                )
            )
            path.chmod(0o600)
            store = MemoryStore(self)
            service = SourceAccounts(store, KnowledgeStub(store), path)
            result = service.dispatch("source_accounts", {}, Principal())
            account = next(
                item for item in result["accounts"] if item["account_id"] == "gh"
            )
            self.assertEqual(account["state"], "reauth_required")
            self.assertNotIn("vault:missing", json.dumps(result))
